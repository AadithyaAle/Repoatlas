"""Read stack traces and error messages, and locate them in a set of source files.

Pure functions over text. Understands Python tracebacks, pytest output, V8 (Node, Chrome) and
Firefox stacks, and any `path.ext:line` or `path.ext(line,col)` a compiler prints.
"""

import ast
import posixpath
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from tree_sitter import Node

from app.engine.ast_parser import SUPPORTED_EXTENSIONS, detect_language, parse_js_tree
from app.engine.types import Language

MAX_TRACE_CHARS = 20_000
_MAX_LINE_CHARS = 1_000

_PY_FRAME = re.compile(r'^\s*File "([^"]+)", line (\d+)(?:, in (.+))?$')
_PYTEST_FRAME = re.compile(r"^([^\s:]+\.py):(\d+): (?:in (\S+)|\w+)")
_LOCATION = re.compile(r"^(.+?):(\d+)(?::\d+)?$")
_FIREFOX_FRAME = re.compile(r"^([^@\s]*)@(\S+):(\d+):\d+$")
_EXTENSIONS = "|".join(
    sorted((re.escape(e[1:]) for e in SUPPORTED_EXTENSIONS), key=len, reverse=True)
)
_ANY_LOCATION = re.compile(
    rf"((?:[A-Za-z]:)?[\w@./\\~+$\[\]-]+\.(?:{_EXTENSIONS}))(?::(\d+)|\((\d+),\d+\))"
)
_ERROR = re.compile(
    r"^(?:E\s+)?(?:Uncaught\s+)?(?:\(in promise\)\s+)?"
    r"([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt|Warning|NotFound|Timeout))\b"
    r"(?:\s*\[\w+\])?(?::\s*(.*))?$"
)
_URL_PREFIX = re.compile(r"^(?:webpack-internal:///|webpack://[^/]*/|file://|https?://[^/]+/)")
_THIRD_PARTY = re.compile(
    r"(^|/)(site-packages|dist-packages|node_modules|lib/python\d[\d.]*)/|^node:|^<|^internal/"
)


@dataclass(frozen=True, slots=True)
class Frame:
    path: str  # as printed in the trace, slashes and URL prefixes normalised
    line: int
    function: str | None = None


@dataclass(frozen=True, slots=True)
class Trace:
    error: str | None  # exception class, e.g. "TypeError"
    message: str
    frames: list[Frame]  # where it failed first, its callers after


def _clean_path(raw: str) -> str:
    path = _URL_PREFIX.sub("", raw.strip().replace("\\", "/"))
    path = path.split("?")[0]
    path = re.sub(r"^\([a-z-]+\)/", "", path)  # webpack layer, e.g. "(rsc)/./src/a.ts"
    return path.removeprefix("./")


def _js_frame(line: str) -> Frame | None:
    body = line.strip()
    if body.startswith("at "):
        body = body[3:].removeprefix("async ")
        function: str | None = None
        if body.endswith(")") and " (" in body:
            function, body = body[:-1].split(" (", 1)
        match = _LOCATION.match(body)
        if match:
            return Frame(_clean_path(match.group(1)), int(match.group(2)), function)
    elif match := _FIREFOX_FRAME.match(body):
        return Frame(_clean_path(match.group(2)), int(match.group(3)), match.group(1) or None)
    return None


def parse_trace(text: str) -> Trace:
    if len(text) > MAX_TRACE_CHARS:  # both ends matter: V8 fails at the top, Python at the bottom
        half = MAX_TRACE_CHARS // 2
        text = f"{text[:half]}\n{text[-half:]}"
    outer_first: list[Frame] = []  # Python order
    inner_first: list[Frame] = []  # everyone else
    errors: list[tuple[str, str]] = []
    first_line = ""
    for raw in text.splitlines():
        line = raw[:_MAX_LINE_CHARS].rstrip()
        first_line = first_line or line.strip()
        if match := _PY_FRAME.match(line) or _PYTEST_FRAME.match(line):
            function = match.group(3)
            name = None if function in (None, "<module>") else function
            outer_first.append(Frame(_clean_path(match.group(1)), int(match.group(2)), name))
        elif frame := _js_frame(line):
            inner_first.append(frame)
        elif match := _ERROR.match(line.strip()):
            errors.append((match.group(1), match.group(2) or ""))
        else:
            for path, colon, paren in _ANY_LOCATION.findall(line):
                inner_first.append(Frame(_clean_path(path), int(colon or paren)))
    frames = list(dict.fromkeys([*reversed(outer_first), *inner_first]))  # recursion repeats frames
    if errors:
        # A Python chain ends with the exception that escaped; V8 prints it first.
        error, message = errors[-1] if outer_first else errors[0]
        return Trace(error, message, frames)
    return Trace(None, first_line, frames)


# --------------------------------------------------------------------------------------------
# Trace path -> repository path
# --------------------------------------------------------------------------------------------


class PathMatcher:
    """Maps paths from another machine or folder (`/app/src/a.py`) onto repository paths."""

    def __init__(self, paths: Iterable[str]) -> None:
        self._by_name: dict[str, list[str]] = defaultdict(list)
        for path in paths:
            self._by_name[posixpath.basename(path)].append(path)

    def match(self, path: str, root: str) -> list[str]:
        """Best repository paths for `path`; more than one when it is ambiguous."""
        relative = path.removeprefix(root.rstrip("/") + "/")
        if _THIRD_PARTY.search(relative):
            return []
        candidates = self._by_name.get(posixpath.basename(relative), [])
        if relative in candidates:
            return [relative]
        wanted = relative.strip("/").split("/")
        scored: list[tuple[int, str]] = []
        for candidate in candidates:
            parts = candidate.split("/")
            common = 0
            for a, b in zip(reversed(wanted), reversed(parts), strict=False):
                if a != b:
                    break
                common += 1
            # One is a suffix of the other, or they share at least a folder and a name.
            if common >= 2 or common in (len(parts), len(wanted)):
                scored.append((common, candidate))
        best = max((s for s, _ in scored), default=0)
        return sorted(c for s, c in scored if s == best)


# --------------------------------------------------------------------------------------------
# Line -> enclosing function
# --------------------------------------------------------------------------------------------

_JS_SYMBOLS = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "function_expression",
        "arrow_function",
        "method_definition",
        "class_declaration",
        "abstract_class_declaration",
    }
)


def _js_name(node: Node) -> str | None:
    named = node.child_by_field_name("name")
    if named is None and node.parent is not None and node.parent.type == "variable_declarator":
        named = node.parent.child_by_field_name("name")
    raw = named.text if named is not None else None
    return raw.decode("utf-8", "replace") if raw else None


def symbol_at(path: str, source: str, line: int) -> str | None:
    """Dotted name of the innermost named function or class around `line`, e.g. `Store.save`."""
    language = detect_language(path)
    names: list[str] = []
    if language is Language.PYTHON:
        try:
            body: list[ast.AST] = list(ast.parse(source).body)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return None
        while body:
            node = body.pop()
            if not isinstance(node, ast.stmt | ast.excepthandler | ast.match_case):
                continue
            if isinstance(node, ast.stmt | ast.excepthandler) and not (
                node.lineno <= line <= (node.end_lineno or node.lineno)
            ):
                continue
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                names.append(node.name)
                body = []
            body.extend(ast.iter_child_nodes(node))
    elif language in (Language.JAVASCRIPT, Language.TYPESCRIPT):
        current: Node | None = parse_js_tree(path, source)
        while current is not None:
            if current.type in _JS_SYMBOLS and (name := _js_name(current)):
                names.append(name)
            current = next(
                (
                    c
                    for c in current.named_children
                    if c.start_point.row < line <= c.end_point.row + 1
                ),
                None,
            )
    return ".".join(names) or None
