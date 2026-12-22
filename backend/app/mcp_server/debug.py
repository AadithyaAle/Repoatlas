"""Map a stack trace or error message to the code, callers and tests that matter for it."""

import re
from itertools import pairwise
from typing import Any

from app.engine.stacktrace import Frame, PathMatcher, Trace, parse_trace, symbol_at
from app.engine.types import AnalysisResult
from app.mcp_server.budget import Page, clip
from app.mcp_server.queries import Json, is_test_path, tests_for
from app.mcp_server.workspace import Index, Workspace, WorkspaceError

_CONTEXT_LINES = 3
_MAX_CODE_CHARS = 160
_MAX_FRAMES = 30
_WORDS = re.compile(r"[A-Za-z_]\w+")
_QUOTED_NAME = re.compile(
    r"['\"`]([A-Za-z_$][\w$.]*)['\"`]|\b([A-Za-z_$][\w$]*) is not (?:a|defined)"
)
_IMPORT_LINE = re.compile(r"^\s*(?:from|import|export\s*\{)\b|\brequire\(")
_HINTS: tuple[tuple[str, str], ...] = (
    (
        r"partially initialized module|before initialization|circular import",
        "Import cycle: move the shared code to a module that imports neither side.",
    ),
    (
        r"No module named|Cannot find module|Module not found|cannot import name",
        "Import problem: check the path, the exported name and that the package is installed.",
    ),
    (
        r"maximum recursion depth|Maximum call stack",
        "Runaway recursion: check the base case of the repeating frames.",
    ),
    (
        r"NoneType|of undefined|of null|is undefined|is null",
        "A value is missing: find where it is produced (often a caller), do not just guard here.",
    ),
    (
        r"was never awaited|\[object Promise\]|coroutine",
        "A coroutine or promise is used without await: check the call on this line.",
    ),
)


def _code(source: str, line: int) -> list[str]:
    lines = source.splitlines()
    first = max(1, line - _CONTEXT_LINES)
    return [
        f"{n}{'>' if n == line else ' '} {clip(lines[n - 1], _MAX_CODE_CHARS)}"
        for n in range(first, min(len(lines), line + _CONTEXT_LINES) + 1)
    ]


def _callers(index: Index, path: str, symbol: str) -> list[str]:
    """`file:line` of each use of `symbol`, in its own file and in files importing it."""
    name = symbol.rsplit(".", 1)[-1]
    use = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
    definition = re.compile(
        rf"\b(?:def|class|function\*?|const|let|var)\s+{re.escape(name)}(?![\w$])"
    )
    importers = index.result.graph.reverse_adjacency.get(path, [])
    ordered = [
        path,
        *sorted((p for p in importers if p != path), key=lambda p: (is_test_path(p), p)),
    ]
    out: list[str] = []
    for candidate in ordered:
        source = index.sources.get(candidate, "")
        if name not in source:
            continue
        for number, text in enumerate(source.splitlines(), start=1):
            if use.search(text) and not (_IMPORT_LINE.search(text) or definition.search(text)):
                out.append(f"{candidate}:{number}")
    return out


def _definitions(result: AnalysisResult, message: str) -> list[str]:
    """Where the names the message mentions are defined."""
    names = {part for a, b in _QUOTED_NAME.findall(message) for part in (a or b).split(".")}
    if not names:
        return []
    return [
        f"{path} {name}"
        for path, parsed in result.files.items()
        for name in dict.fromkeys([*parsed.classes, *parsed.functions, *parsed.exports])
        if name in names
    ]


def _message_sources(index: Index, trace: Trace) -> list[str]:
    """Lines that probably produce the message. Values are interpolated into messages at run
    time, so lines are ranked by the word pairs they share with it, not by exact match."""
    words = [w.lower() for w in _WORDS.findall(trace.message)][:60]
    pairs = set(pairwise(words))
    if not pairs:
        return []
    vocabulary = set(words)
    hits: list[tuple[float, bool, str, int, str]] = []
    for path, source in index.sources.items():
        lowered = source.lower()
        if not any(a in lowered and b in lowered for a, b in pairs):
            continue
        for number, text in enumerate(lowered.splitlines(), start=1):
            if not ('"' in text or "'" in text or "`" in text):
                continue
            here = _WORDS.findall(text)
            shared = len(pairs & set(pairwise(here)))
            if shared:
                score = shared + 0.5 * len(vocabulary & set(here))
                hits.append((-score, is_test_path(path), path, number, text))
    hits.sort()
    if not hits:
        return []
    best = hits[0][0]
    return [
        f"{path}:{number} {clip(index.sources[path].splitlines()[number - 1].strip(), 120)}"
        for score, _, path, number, _ in hits
        if score <= best / 2
    ]


def _locate(
    index: Index, ws: Workspace, frames: list[Frame]
) -> tuple[list[tuple[Frame, str]], list[str], int]:
    """(frames in this repository, ambiguous locations, frames outside it)."""
    matcher = PathMatcher(index.sources)
    inside: list[tuple[Frame, str]] = []
    ambiguous: list[str] = []
    outside = 0
    for frame in frames:
        matches = matcher.match(frame.path, ws.root.as_posix())
        if len(matches) == 1:
            inside.append((frame, matches[0]))
        elif matches:
            ambiguous.append(f"{frame.path}:{frame.line} could be {', '.join(matches[:3])}")
        else:
            outside += 1
    return inside, ambiguous, outside


def debug_error(ws: Workspace, error: str) -> Json:
    if not error.strip():
        raise WorkspaceError("Paste the stack trace or error message")
    index = ws.index()
    result = index.result
    trace = parse_trace(error)
    inside, ambiguous, outside = _locate(index, ws, trace.frames)
    summary = f"{trace.error}: {trace.message}" if trace.error else trace.message
    out: Json = {"message": clip(summary, 200)}
    hint = next((h for pattern, h in _HINTS if re.search(pattern, summary, re.I)), None)
    if hint:
        out["hint"] = hint

    if inside:
        # An assertion fails inside the test; the code under test is the better place to start.
        start = next((f for f in inside if not is_test_path(f[1])), inside[0])
        frame, path = start
        source = index.sources[path]
        symbol = symbol_at(path, source, frame.line) or frame.function
        location: Json = {"at": f"{path}:{frame.line}"}
        if symbol:
            location["in"] = symbol
        if frame.line <= source.count("\n") + 1:
            location["code"] = _code(source, frame.line)
        else:
            location["stale"] = "the file is shorter than this line: the trace is from other code"
        head = ws.head()
        changed = set(ws.changed_files(head)) if head else set()
        if path in changed:
            location["uncommitted_changes"] = True
        out["start_here"] = location
        out["frames"] = Page([_frame(f, p, p in changed) for f, p in inside[:_MAX_FRAMES]])
        if symbol:
            out["callers"] = Page(_callers(index, path, symbol))
        cycles = [c for c in result.cycles.cycles if path in c]
        if cycles and hint and hint.startswith("Import"):
            out["in_cycle"] = Page(cycles[0], cap=8)
        out["tests"] = Page(tests_for(result, [path]))
    if ambiguous:
        out["ambiguous"] = Page(ambiguous, cap=5)
    if outside:
        out["frames_outside_repo"] = outside
    if definitions := _definitions(result, summary):
        out["definitions"] = Page(definitions, cap=5)
    if not inside and (origins := _message_sources(index, trace)):
        out["message_sources"] = Page(origins)
    out["next"] = _next(out)
    return out


def _frame(frame: Frame, path: str, changed: bool) -> str:
    where = f"{path}:{frame.line}"
    if frame.function:
        where += f" {clip(frame.function, 80)}"
    return f"{where} (uncommitted changes)" if changed else where


def _next(out: dict[str, Any]) -> str:
    if "start_here" in out:
        return (
            "Read start_here, then the callers that pass the bad value. Reproduce with one of "
            "tests before fixing; run check_change after."
        )
    if "message_sources" in out:
        return "No trace line is in this repository. message_sources are lines with similar text."
    return "Nothing here matches. Paste the full stack trace, file paths and line numbers included."
