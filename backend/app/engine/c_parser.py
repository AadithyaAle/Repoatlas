"""C / C++ extraction with tree-sitter: `#include`s, top-level functions and classes/structs.

Includes are found anywhere outside function bodies (inside `#ifdef`, `namespace`,
`extern "C"` ...). A quoted include keeps its bare path (`foo/bar.h`); a system include keeps
its angle brackets (`<vector>`) so the resolver can tell them apart. Function definitions and
prototypes, and named class/struct/union definitions, are collected from the top level and from
namespaces, `extern "C"` blocks, templates and preprocessor conditionals. Non-`static` names are
treated as exports (what other translation units can link against).
"""

import re

from tree_sitter import Node

from app.engine.types import ImportKind, ImportRef, Language, ParsedFile

C_EXTENSIONS: dict[str, Language] = {
    ".c": Language.C,
    ".h": Language.C,  # refined to C++ by `looks_like_cpp` when the header uses C++ syntax
    ".cc": Language.CPP,
    ".cpp": Language.CPP,
    ".cxx": Language.CPP,
    ".c++": Language.CPP,
    ".hh": Language.CPP,
    ".hpp": Language.CPP,
    ".hxx": Language.CPP,
    ".h++": Language.CPP,
    ".ipp": Language.CPP,
    ".inl": Language.CPP,
    ".tpp": Language.CPP,
    ".ixx": Language.CPP,
    ".cppm": Language.CPP,
}

_CPP_HINT_RE = re.compile(
    r"^\s*(namespace\s+\w|template\s*<|class\s+\w+[^;]*\{|using\s+namespace\b)"
    r"|\bstd::|\bpublic:|\bprivate:|\bprotected:",
    re.M,
)

# Containers whose children are still "top level" for naming purposes.
_TRANSPARENT = frozenset(
    {
        "translation_unit",
        "declaration_list",  # namespace / extern "C" body
        "namespace_definition",
        "linkage_specification",
        "template_declaration",
        "preproc_if",
        "preproc_ifdef",
        "preproc_else",
        "preproc_elif",
        "preproc_elifdef",
        "export_declaration",
    }
)
_RECORD_TYPES = frozenset({"class_specifier", "struct_specifier", "union_specifier"})
_NAME_TYPES = frozenset(
    {
        "identifier",
        "field_identifier",
        "qualified_identifier",
        "operator_name",
        "destructor_name",
        "template_function",
    }
)


def looks_like_cpp(source: str) -> bool:
    """A `.h` header written in C++ (classes, namespaces, templates)."""
    return _CPP_HINT_RE.search(source) is not None


def _text(node: Node | None) -> str:
    text = node.text if node is not None else None
    return text.decode("utf-8", errors="replace") if text is not None else ""


def _append_unique(items: list[str], name: str) -> None:
    if name and name not in items:
        items.append(name)


def _declarator_name(node: Node | None) -> str | None:
    """Walk `declarator` fields (pointer/reference/function declarators) down to the name."""
    depth = 0
    while node is not None and depth < 16:
        if node.type in _NAME_TYPES:
            return _text(node)
        if node.type == "function_declarator":
            node = node.child_by_field_name("declarator")
        else:
            inner = node.child_by_field_name("declarator")
            if inner is None:
                inner = next(
                    (c for c in node.named_children if c.type.endswith("declarator")), None
                )
            node = inner
        depth += 1
    return None


def _has_function_declarator(node: Node | None) -> bool:
    depth = 0
    while node is not None and depth < 16:
        if node.type == "function_declarator":
            return True
        node = node.child_by_field_name("declarator")
        depth += 1
    return False


def _is_static(node: Node) -> bool:
    return any(
        c.type == "storage_class_specifier" and _text(c) == "static" for c in node.named_children
    )


def _record(node: Node, parsed: ParsedFile, *, exported: bool) -> None:
    if node.child_by_field_name("body") is None:
        return  # forward declaration / elaborated type use
    name = _text(node.child_by_field_name("name"))
    if name:
        _append_unique(parsed.classes, name)
        if exported:
            _append_unique(parsed.exports, name)


def _collect_declarations(root: Node, parsed: ParsedFile) -> None:
    """Pre-order walk through transparent containers so names come out in source order."""
    stack = list(reversed(root.named_children))
    while stack:
        node = stack.pop()
        if node.type in _TRANSPARENT:
            stack.extend(reversed(node.named_children))
        else:
            _declaration(node, parsed)


def _declaration(node: Node, parsed: ParsedFile) -> None:
    kind = node.type
    if kind == "function_definition":
        name = _declarator_name(node.child_by_field_name("declarator"))
        if name:
            _append_unique(parsed.functions, name)
            if not _is_static(node):
                _append_unique(parsed.exports, name)
        return
    if kind in {"declaration", "field_declaration"}:
        declarator = node.child_by_field_name("declarator")
        if _has_function_declarator(declarator) and not _is_static(node):
            name = _declarator_name(declarator)
            if name:
                _append_unique(parsed.exports, name)  # prototype: part of the public surface
        type_node = node.child_by_field_name("type")
        if type_node is not None and type_node.type in _RECORD_TYPES:
            _record(type_node, parsed, exported=True)
        return
    if kind in _RECORD_TYPES:
        _record(node, parsed, exported=True)
    elif kind == "type_definition":
        type_node = node.child_by_field_name("type")
        if type_node is not None and type_node.type in _RECORD_TYPES:
            _record(type_node, parsed, exported=True)


def _collect_includes(root: Node, parsed: ParsedFile) -> None:
    stack = [root]
    found: list[Node] = []
    while stack:
        node = stack.pop()
        if node.type == "preproc_include":
            found.append(node)
            continue
        if node.type in {"compound_statement", "field_declaration_list", "string_literal"}:
            continue  # includes inside bodies are vanishingly rare and slow to scan for
        stack.extend(node.named_children)
    found.sort(key=lambda n: n.start_byte)
    for node in found:
        path = node.child_by_field_name("path")
        if path is None:
            continue
        if path.type == "system_lib_string":
            specifier = _text(path).strip()
        elif path.type == "string_literal":
            specifier = _text(path).strip()[1:-1]
        else:
            continue  # computed include (`#include MACRO`)
        if specifier.strip("<>"):
            parsed.imports.append(
                ImportRef(
                    specifier=specifier, kind=ImportKind.STATIC, line=node.start_point.row + 1
                )
            )


def parse_c_family(root: Node, parsed: ParsedFile) -> None:
    _collect_includes(root, parsed)
    _collect_declarations(root, parsed)
