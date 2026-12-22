"""Static lint and cleanup findings: dead code, unused imports, risky patterns.

Pure functions over source text; analysed code is parsed, never imported or executed. Detectors
prefer missing a problem to reporting a false one, because agents act on what they are told.
Anything that static analysis cannot be sure about (unused exports, unused files) is `info`.
"""

import ast
import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import chain, pairwise

from tree_sitter import Node

from app.engine.ast_parser import parse_js_tree
from app.engine.lint_rules import RULES, Rule, Severity
from app.engine.source_filter import is_test_path
from app.engine.types import AnalysisResult, FileRole, Language

_WORD = re.compile(r"[A-Za-z_$][\w$]*")
_NOQA = re.compile(r"#\s*noqa(?::\s*([A-Z0-9, ]+))?", re.I)
_ESLINT = re.compile(r"eslint-disable-(line|next-line)\b([^*\n]*)")
_OWN_IGNORE = re.compile(r"repoatlas-ignore(?::\s*([\w, -]+))?")
_JS = frozenset({Language.JAVASCRIPT, Language.TYPESCRIPT})
SEVERITY_ORDER = {Severity.ERROR: 0, Severity.WARNING: 1, Severity.INFO: 2}


@dataclass(frozen=True, slots=True)
class Finding:
    rule: Rule
    path: str
    line: int  # 1-based
    message: str


@dataclass(frozen=True, slots=True)
class _Hit:
    rule: str
    line: int
    message: str


# --------------------------------------------------------------------------------------------
# Suppressions
# --------------------------------------------------------------------------------------------


def _suppressed(rule: Rule, line: int, lines: list[str]) -> bool:
    current = lines[line - 1] if 0 < line <= len(lines) else ""
    previous = lines[line - 2] if line >= 2 else ""
    if m := _NOQA.search(current):
        codes = [c.strip().upper() for c in (m.group(1) or "").split(",") if c.strip()]
        if not codes or (rule.ruff and any(c.startswith(rule.ruff) for c in codes)):
            return True
        # Broad-except codes explain a deliberate catch-all, whichever linter they come from.
        if rule.id in {"swallowed-error", "bare-except"} and {"BLE001", "E722", "S110"} & set(
            codes
        ):
            return True
    for text, where in ((current, "line"), (previous, "next-line")):
        m = _ESLINT.search(text)
        if m and m.group(1) == where:
            names = m.group(2).split("--")[0].strip()
            short = (rule.eslint or "").rsplit("/", 1)[-1]
            if not names or (short and short in names):
                return True
    for text in (current, previous):
        if m := _OWN_IGNORE.search(text):
            names = m.group(1)
            if not names or rule.id in names:
                return True
    return False


def _finish(path: str, source: str, hits: Iterable[_Hit]) -> list[Finding]:
    lines = source.splitlines()
    return [
        Finding(RULES[hit.rule], path, hit.line, hit.message)
        for hit in set(hits)
        if not _suppressed(RULES[hit.rule], hit.line, lines)
    ]


# --------------------------------------------------------------------------------------------
# Python
# --------------------------------------------------------------------------------------------

_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (*_FUNCS, ast.Lambda, ast.ClassDef)
_TERMINAL = (ast.Return, ast.Raise, ast.Break, ast.Continue)
# Everything `_scan_python` looks at: statements, plus the expressions it has a check for.
_INTERESTING = (ast.mod, ast.stmt, ast.ExceptHandler, ast.match_case, ast.Call)
_REQUESTS = {f"requests.{m}" for m in ("get", "post", "put", "patch", "delete", "head", "request")}


def _dotted(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    return ".".join([node.id, *reversed(parts)])


def _own_nodes(func: ast.AST) -> Iterator[ast.AST]:
    """Nodes that run as part of `func` itself, not of functions or classes nested in it."""
    stack = list(ast.iter_child_nodes(func))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _SCOPES):
            stack.extend(ast.iter_child_nodes(node))


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _is_const(node: ast.expr | None, value: object) -> bool:
    return isinstance(node, ast.Constant) and node.value is value


def _py_unused_imports(
    path: str, nodes: list[ast.AST], imported_elsewhere: frozenset[str]
) -> Iterator[_Hit]:
    base = posixpath.basename(path)
    if base in {"__init__.py", "conftest.py"}:
        return  # imports there are the module's public surface / shared fixtures
    used: set[str] = set()
    optional: set[int] = set()  # imports probing for a dependency
    for node in nodes:
        if isinstance(node, ast.Name):
            used.add(node.id)
        elif isinstance(node, ast.arg):
            used.add(node.arg)  # pytest fixtures are used by parameter name
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if len(node.value) <= 300:  # string annotations, __all__
                used.update(_WORD.findall(node.value))
        elif isinstance(node, ast.Try):
            optional.update(id(n) for stmt in node.body for n in ast.walk(stmt))
    for node in nodes:
        if not isinstance(node, ast.Import | ast.ImportFrom) or id(node) in optional:
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        for alias in node.names:
            if alias.name == "*" or alias.asname == alias.name:
                continue  # `import x as x` is the explicit re-export form
            bound = alias.asname or alias.name.split(".")[0]
            if bound.startswith("_") or bound in used or bound in imported_elsewhere:
                continue
            yield _Hit("unused-import", alias.lineno, f"`{bound}` is imported but never used")


def _py_blocks(node: ast.AST) -> Iterator[list[ast.stmt]]:
    for name in ("body", "orelse", "finalbody"):
        block = getattr(node, name, None)
        if isinstance(block, list) and block and isinstance(block[0], ast.stmt):
            yield block


def _py_except(node: ast.ExceptHandler) -> Iterator[_Hit]:
    if node.type is None:
        if not any(isinstance(n, ast.Raise) for n in ast.walk(node)):
            yield _Hit("bare-except", node.lineno, "bare except catches everything")
        return
    silent = all(
        isinstance(s, ast.Pass) or (isinstance(s, ast.Expr) and _is_const(s.value, Ellipsis))
        for s in node.body
    )
    if silent and _dotted(node.type) in {"Exception", "BaseException"}:
        yield _Hit("swallowed-error", node.lineno, "exception is caught and silently dropped")


def _py_call(node: ast.Call) -> Iterator[_Hit]:
    name = _dotted(node.func)
    if name in {"eval", "exec"} and node.args and not isinstance(node.args[0], ast.Constant):
        yield _Hit("dynamic-eval", node.lineno, f"{name}() on a computed value")
    if name in {"breakpoint", "pdb.set_trace", "ipdb.set_trace"}:
        yield _Hit("debugger-left", node.lineno, f"{name}() left in the code")
    if _is_const(_keyword(node, "shell"), True):
        command = node.args[0] if node.args else _keyword(node, "args")
        if name.startswith("subprocess.") and not isinstance(command, ast.Constant):
            yield _Hit("shell-injection", node.lineno, f"{name} runs a computed shell command")
    if name.split(".")[0] in {"requests", "httpx"} and _is_const(_keyword(node, "verify"), False):
        yield _Hit("tls-verify-off", node.lineno, f"{name} disables certificate checks")
    if (
        name in _REQUESTS
        and _keyword(node, "timeout") is None
        and all(k.arg is not None for k in node.keywords)  # **kwargs may carry it
    ):
        yield _Hit("request-no-timeout", node.lineno, f"{name} has no timeout")


def _py_function(
    node: ast.FunctionDef | ast.AsyncFunctionDef, method: bool, test: bool
) -> Iterator[_Hit]:
    for default in [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]:
        literal = isinstance(default, ast.List | ast.Dict | ast.Set)
        built = isinstance(default, ast.Call) and _dotted(default.func) in {"list", "dict", "set"}
        if literal or built:
            yield _Hit("mutable-default", default.lineno, f"mutable default in {node.name}()")
    if not isinstance(node, ast.AsyncFunctionDef):
        return
    own = list(_own_nodes(node))
    for child in own:
        if isinstance(child, ast.Call):
            called = _dotted(child.func)
            if called == "time.sleep" or called in _REQUESTS:
                message = f"{called} blocks the event loop in async {node.name}()"
                yield _Hit("blocking-in-async", child.lineno, message)
    awaits = (ast.Await, ast.AsyncFor, ast.AsyncWith, ast.Yield, ast.YieldFrom)
    uses = any(isinstance(n, awaits) or getattr(n, "is_async", 0) for n in own)
    trivial = all(isinstance(s, ast.Pass | ast.Expr | ast.Raise) for s in node.body)
    if not (uses or method or test or trivial or node.decorator_list):
        yield _Hit("async-without-await", node.lineno, f"async {node.name}() never awaits")


def _scan_python(path: str, source: str, imported_elsewhere: frozenset[str]) -> list[_Hit]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []  # reported as parse_warning by the parser
    test = is_test_path(path)
    nodes = list(ast.walk(tree))
    hits = list(_py_unused_imports(path, nodes, imported_elsewhere))
    methods = {id(child) for n in nodes if isinstance(n, ast.ClassDef) for child in n.body}
    for node in nodes:
        if not isinstance(node, _INTERESTING):
            continue
        for block in _py_blocks(node):
            for stmt, after in pairwise(block):
                if isinstance(stmt, _TERMINAL):
                    rest = block[block.index(after) :]
                    # `return; yield` is the idiom for an empty generator.
                    if not any(isinstance(n, ast.Yield) for s in rest for n in ast.walk(s)):
                        kind = type(stmt).__name__.lower()
                        hits.append(
                            _Hit("unreachable-code", after.lineno, f"code after {kind} never runs")
                        )
                    break
        if isinstance(node, ast.ExceptHandler):
            hits.extend(_py_except(node))
        elif isinstance(node, ast.Call):
            hits.extend(_py_call(node))
        elif isinstance(node, _FUNCS):
            hits.extend(_py_function(node, id(node) in methods, test))
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            name = _dotted(node.value.func)
            if name in {"asyncio.create_task", "asyncio.ensure_future"}:
                hits.append(_Hit("dangling-task", node.lineno, f"result of {name} is discarded"))
    return hits


# --------------------------------------------------------------------------------------------
# JavaScript / TypeScript
# --------------------------------------------------------------------------------------------

_JS_FUNCS = frozenset(
    {
        "function_declaration",
        "function_expression",
        "arrow_function",
        "method_definition",
        "generator_function",
        "generator_function_declaration",
    }
)
_JS_TERMINAL = frozenset(
    {"return_statement", "throw_statement", "break_statement", "continue_statement"}
)
# Hoisted or type-only declarations are fine after a return.
_JS_HOISTED = frozenset(
    {
        "comment",
        "empty_statement",
        "function_declaration",
        "generator_function_declaration",
        "interface_declaration",
        "type_alias_declaration",
    }
)
_JS_REFERENCES = frozenset({"identifier", "type_identifier", "shorthand_property_identifier"})
_EFFECTS = frozenset({"useEffect", "useLayoutEffect", "React.useEffect", "React.useLayoutEffect"})


def _text(node: Node | None) -> str:
    raw = node.text if node is not None else None
    return raw.decode("utf-8", "replace") if raw is not None else ""


def _line(node: Node) -> int:
    return node.start_point.row + 1


def _walk(root: Node, *, into_functions: bool = True) -> Iterator[Node]:
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        if into_functions or node is root or node.type not in _JS_FUNCS:
            stack.extend(reversed(node.children))


def _js_unused_imports(root: Node, used: set[str], has_jsx: bool) -> Iterator[_Hit]:
    bound: list[tuple[str, int]] = []
    for stmt in root.named_children:
        if stmt.type != "import_statement":
            continue
        for clause in (c for c in stmt.named_children if c.type == "import_clause"):
            for part in clause.named_children:
                if part.type == "identifier":
                    bound.append((_text(part), _line(part)))
                elif part.type == "namespace_import":
                    bound.extend((_text(c), _line(c)) for c in part.named_children)
                elif part.type == "named_imports":
                    for spec in part.named_children:
                        name = spec.child_by_field_name("alias") or spec.child_by_field_name("name")
                        bound.append((_text(name), _line(spec)))
    for bound_name, line in bound:
        if bound_name in used or bound_name.startswith("_") or (bound_name == "React" and has_jsx):
            continue
        yield _Hit("unused-import", line, f"`{bound_name}` is imported but never used")


def _js_unreachable(node: Node) -> Iterator[_Hit]:
    statements = node.named_children
    for i, stmt in enumerate(statements):
        if stmt.type not in _JS_TERMINAL:
            continue
        after = next((s for s in statements[i + 1 :] if s.type not in _JS_HOISTED), None)
        if after is not None:
            kind = stmt.type.removesuffix("_statement")
            yield _Hit("unreachable-code", _line(after), f"code after {kind} never runs")
        return


def _js_call(node: Node) -> Iterator[_Hit]:
    name = _text(node.child_by_field_name("function"))
    args = node.child_by_field_name("arguments")
    values = [a for a in args.named_children if a.type != "comment"] if args is not None else []
    if name == "eval" and values and values[0].type != "string":
        yield _Hit("dynamic-eval", _line(node), "eval() on a computed value")
    if (
        name in {"setInterval", "window.setInterval"}
        and node.parent is not None
        and node.parent.type == "expression_statement"
    ):
        yield _Hit("interval-never-cleared", _line(node), "setInterval id is discarded")
    if name in _EFFECTS and values and values[0].type in _JS_FUNCS:
        yield from _js_effect(values[0])


def _js_effect(callback: Node) -> Iterator[_Hit]:
    body = callback.child_by_field_name("body")
    if body is None or body.type != "statement_block":
        return
    leak: str | None = None
    for node in _walk(body, into_functions=False):
        if node.type == "return_statement" and node.named_children:
            return  # returns a cleanup (or something we cannot judge)
        if node.type != "call_expression":
            continue
        name = _text(node.child_by_field_name("function"))
        if name.endswith("addEventListener"):
            options = _text(node.child_by_field_name("arguments"))
            if "once" not in options and "signal" not in options:
                leak = leak or "adds a listener"
        elif name in {"setInterval", "window.setInterval"}:
            leak = leak or "starts an interval"
    if leak:
        yield _Hit("effect-without-cleanup", _line(callback), f"effect {leak}, returns no cleanup")


def _js_async(node: Node) -> Iterator[_Hit]:
    if node.type == "method_definition" or not any(c.type == "async" for c in node.children):
        return
    body = node.child_by_field_name("body")
    if body is None or body.type != "statement_block" or not body.named_children:
        return
    for child in _walk(body, into_functions=False):
        if child.type in {"await_expression", "yield_expression"}:
            return
        if child.type == "for_in_statement" and any(c.type == "await" for c in child.children):
            return
    name = _text(node.child_by_field_name("name"))
    if not name and node.parent is not None and node.parent.type == "variable_declarator":
        name = _text(node.parent.child_by_field_name("name"))
    if name:  # anonymous callbacks are usually dictated by the API they are passed to
        yield _Hit("async-without-await", _line(node), f"async {name}() never awaits")


def _scan_js(path: str, source: str) -> list[_Hit]:
    root = parse_js_tree(path, source)
    test = is_test_path(path)
    framework = bool(_FRAMEWORK_FILE.search(path))
    hits: list[_Hit] = []
    used: set[str] = set()
    has_jsx = False
    statements = [s for s in root.children if s.type != "import_statement"]
    hits.extend(_js_unreachable(root))
    for node in chain.from_iterable(map(_walk, statements)):
        if node.type in _JS_REFERENCES:
            used.add(_text(node))
        elif node.type.startswith("jsx_"):
            has_jsx = True
        elif node.type in {"statement_block", "switch_case", "switch_default"}:
            hits.extend(_js_unreachable(node))
        elif node.type == "debugger_statement":
            hits.append(_Hit("debugger-left", _line(node), "debugger statement left in the code"))
        elif node.type == "catch_clause":
            body = node.child_by_field_name("body")
            if body is not None and not body.named_children:  # a comment counts as a reason
                message = "exception is caught and silently dropped"
                hits.append(_Hit("swallowed-error", _line(node), message))
        elif node.type == "call_expression":
            hits.extend(_js_call(node))
        elif node.type == "new_expression":
            name = _text(node.child_by_field_name("constructor"))
            args = node.child_by_field_name("arguments")
            first = args.named_children[0] if args is not None and args.named_children else None
            if name == "Function" and first is not None:
                hits.append(_Hit("dynamic-eval", _line(node), "new Function() compiles a string"))
            if (
                name == "Promise"
                and first is not None
                and first.type in _JS_FUNCS
                and any(c.type == "async" for c in first.children)
            ):
                hits.append(_Hit("async-promise-executor", _line(node), "async Promise executor"))
        elif node.type == "assignment_expression":
            left = _text(node.child_by_field_name("left"))
            value = node.child_by_field_name("right")
            if (
                left.endswith((".innerHTML", ".outerHTML"))
                and value is not None
                and value.type != "string"
                and not (value.type == "template_string" and "${" not in _text(value))
            ):
                hits.append(_Hit("raw-html", _line(node), "computed value assigned as HTML"))
        elif node.type in _JS_FUNCS and not (test or framework):
            hits.extend(_js_async(node))
    # A recovered tree can miss references, which would turn into false "unused" reports.
    if not root.has_error:
        hits.extend(_js_unused_imports(root, used, has_jsx))
    return hits


# --------------------------------------------------------------------------------------------
# Whole-repository dead code
# --------------------------------------------------------------------------------------------

# Files whose exports are read by a framework or tool rather than by an import.
_FRAMEWORK_FILE = re.compile(
    r"(^|/)((page|layout|route|loading|error|global-error|not-found|template|default|middleware"
    r"|proxy|instrumentation(-client)?|sitemap|robots|manifest|icon|apple-icon|opengraph-image"
    r"|twitter-image|setup|conf|manage|wsgi|asgi|_app|_document)\.[cm]?[jt]sx?|setup\.py|conf\.py"
    r"|manage\.py|wsgi\.py|asgi\.py|__init__\.py|__main__\.py|[^/]*\.config\.[cm]?[jt]s"
    r"|[^/]*\.stories\.[jt]sx?|[^/]*\.setup\.[cm]?[jt]s)$"
    r"|(^|/)(migrations|versions)/"  # run by the migration tool, by folder
)
_RUN_AS_SCRIPT = re.compile(r"""__name__\s*==\s*['"]__main__['"]|\A#!""")


def _imported_names(result: AnalysisResult) -> dict[str, set[str]]:
    """target file -> names other files import from it."""
    names_at: dict[tuple[str, int], set[str]] = defaultdict(set)
    for path, parsed in result.files.items():
        for ref in parsed.imports:
            names_at[path, ref.line].update(ref.names)
    out: dict[str, set[str]] = defaultdict(set)
    for edge in result.graph.edges:
        if edge.source != edge.target:
            out[edge.target] |= names_at[edge.source, edge.line]
    return out


def _decorated(source: str, line: int) -> bool:
    """A decorator directly above: the function is registered somewhere, so it is not dead."""
    lines = source.splitlines()
    above = lines[line - 2].strip() if line >= 2 else ""
    return above.startswith("@") or above in {")", "})", "])"}


def _dead_code(result: AnalysisResult, sources: dict[str, str]) -> dict[str, list[_Hit]]:
    """Top-level symbols and files whose name occurs nowhere else in the indexed code.

    Every occurrence counts as a use, comments and strings included, so names used through
    registries, `getattr` or configuration-like strings are not reported."""
    occurrences: Counter[str] = Counter()
    for text in sources.values():
        occurrences.update(_WORD.findall(text))
    out: dict[str, list[_Hit]] = defaultdict(list)
    for path, parsed in result.files.items():
        source = sources.get(path)
        if source is None or parsed.parse_warning or parsed.language in (Language.C, Language.CPP):
            continue
        if is_test_path(path) or _FRAMEWORK_FILE.search(path):
            continue
        stem = posixpath.splitext(posixpath.basename(path))[0]
        if (
            result.metrics[path].role is FileRole.ISOLATED
            and parsed.loc
            and not occurrences[stem]
            and not _RUN_AS_SCRIPT.search(source)
        ):
            out[path].append(_Hit("unused-file", 1, "file is not imported or mentioned anywhere"))
            continue  # listing each of its symbols as well would only repeat this
        names = [*parsed.functions, *parsed.classes]
        if parsed.language in _JS:
            names += parsed.exports
        for name in dict.fromkeys(names):
            if occurrences[name] != 1 or name.startswith("__"):
                continue
            match = re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", source)
            line = source.count("\n", 0, match.start()) + 1 if match else 1
            if not _decorated(source, line):
                out[path].append(_Hit("unused-symbol", line, f"`{name}` is never used"))
    return out


# path -> (source, names imported from it, hits): what a file's own scan depends on.
ScanCache = dict[str, tuple[str, frozenset[str], list[_Hit]]]


def _scan_file(
    path: str, source: str, language: Language, imported: frozenset[str], cache: ScanCache
) -> list[_Hit]:
    cached = cache.get(path)
    if cached is not None and cached[0] == source and cached[1] == imported:
        return cached[2]
    hits: list[_Hit] = []
    try:
        if language is Language.PYTHON:
            hits = _scan_python(path, source, imported)
        elif language in _JS:
            hits = _scan_js(path, source)
    except RecursionError:
        pass  # one pathological file must never abort the scan
    cache[path] = (source, imported, hits)
    return hits


def scan(
    result: AnalysisResult, sources: dict[str, str], cache: ScanCache | None = None
) -> list[Finding]:
    """Every finding, most severe first, then by path and line.

    Pass the same `cache` again after an edit and only the changed files are re-scanned."""
    cache = {} if cache is None else cache
    for gone in cache.keys() - sources.keys():
        del cache[gone]
    imported = _imported_names(result)
    dead = _dead_code(result, sources)
    findings: list[Finding] = []
    for path in sorted(result.files):
        source = sources.get(path)
        if source is None:
            continue
        language = result.files[path].language
        names = frozenset(imported.get(path, ()))
        hits = [*dead.get(path, ()), *_scan_file(path, source, language, names, cache)]
        findings.extend(_finish(path, source, hits))
    findings.sort(
        key=lambda f: (SEVERITY_ORDER[f.rule.severity], f.path, f.line, f.rule.id, f.message)
    )
    return findings
