"""Which findings a change introduced, as opposed to the ones that were already there.

A finding has no stable identity: its line moves with every edit above it. So each current finding
is paired with an old one, from the strictest match to the loosest, and only those left without a
partner count as new. When in doubt a finding is treated as old, so that agents are not sent after
problems they did not cause.
"""

from collections import defaultdict
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from app.engine.findings import Finding

# Their message names the symbol, which identifies them even when their line is rewritten.
_NAMED_RULES = frozenset({"unused-import", "unused-symbol", "unused-file"})


@dataclass(slots=True)
class _LineMap:
    """How the lines (1-based) of a new text correspond to those of the old one."""

    same: dict[int, int] = field(default_factory=dict)  # new line -> identical old line
    old_hunk: dict[int, int] = field(default_factory=dict)  # rewritten line -> hunk number
    new_hunk: dict[int, int] = field(default_factory=dict)


def _map_lines(old: list[str], new: list[str]) -> _LineMap:
    out = _LineMap()
    if old == new:
        out.same = {n: n for n in range(1, len(new) + 1)}
        return out
    opcodes = SequenceMatcher(None, old, new).get_opcodes()
    for hunk, (tag, i1, i2, j1, j2) in enumerate(opcodes):
        if tag == "equal":
            out.same.update(zip(range(j1 + 1, j2 + 1), range(i1 + 1, i2 + 1), strict=True))
        elif tag == "replace":
            out.old_hunk.update(dict.fromkeys(range(i1 + 1, i2 + 1), hunk))
            out.new_hunk.update(dict.fromkeys(range(j1 + 1, j2 + 1), hunk))
    return out


def _line(lines: list[str], number: int) -> str:
    return lines[number - 1].strip() if 0 < number <= len(lines) else ""


def _unpaired(
    old: list[Finding],
    new: list[Finding],
    old_key: Callable[[Finding], Hashable | None],
    new_key: Callable[[Finding], Hashable | None],
) -> tuple[list[Finding], list[Finding]]:
    """Pair findings one to one on equal keys (None never pairs); return what is left."""
    pool: dict[Hashable, list[Finding]] = defaultdict(list)
    for f in reversed(old):
        if (key := old_key(f)) is not None:
            pool[key].append(f)
    paired: set[int] = set()
    left: list[Finding] = []
    for f in new:
        key = new_key(f)
        if key is not None and pool.get(key):
            paired.add(id(pool[key].pop()))
        else:
            left.append(f)
    return [f for f in old if id(f) not in paired], left


def _by_path(findings: Iterable[Finding]) -> dict[str, list[Finding]]:
    out: dict[str, list[Finding]] = defaultdict(list)
    for f in findings:
        out[f.path].append(f)
    return out


def new_findings(
    old: list[Finding],
    new: list[Finding],
    old_sources: dict[str, str],
    new_sources: dict[str, str],
    unscanned: frozenset[str] = frozenset(),
) -> list[Finding]:
    """The findings of `new` that have no counterpart in `old`, in their original order.

    `unscanned` are files whose old version could not be scanned (a syntax error): their findings
    count as new only on lines the change touched."""
    old_at, new_at = _by_path(old), _by_path(new)
    old_lines = {p: old_sources[p].splitlines() for p in old_at if p in old_sources}
    new_lines = {p: new_sources[p].splitlines() for p in new_at if p in new_sources}
    left_old: list[Finding] = [f for p, fs in old_at.items() if p not in new_at for f in fs]
    left_new: list[Finding] = []

    for path, found in new_at.items():
        if path not in old_sources:
            left_new += found
            continue
        before = old_lines.get(path) or old_sources[path].splitlines()
        after = new_lines.get(path, [])
        lines = _map_lines(before, after)
        was = old_at.get(path, [])
        if path in unscanned:
            left_new += [f for f in found if f.line not in lines.same]
            continue
        if any(f.rule.id == "unused-file" for f in was):
            # Its symbols were just as unused before; only the file was reported then.
            found = [f for f in found if f.rule.id != "unused-symbol" or f.line not in lines.same]
        was, found = _unpaired(
            was,
            found,
            lambda f: (f.rule.id, f.message, f.line),
            lambda f, m=lines: (f.rule.id, f.message, m.same.get(f.line)),  # type: ignore[misc]
        )
        was, found = _unpaired(
            was,
            found,
            lambda f, t=before: _same_file_key(f, t),  # type: ignore[misc]
            lambda f, t=after: _same_file_key(f, t),  # type: ignore[misc]
        )
        was, found = _unpaired(
            was,
            found,
            lambda f, m=lines: _hunk_key(f, m.old_hunk),  # type: ignore[misc]
            lambda f, m=lines: _hunk_key(f, m.new_hunk),  # type: ignore[misc]
        )
        left_old += was
        left_new += found

    # Code moved to another file, or a renamed file.
    _, left_new = _unpaired(
        left_old,
        left_new,
        lambda f: _moved_key(f, old_lines.get(f.path, [])),
        lambda f: _moved_key(f, new_lines.get(f.path, [])),
    )
    introduced = {id(f) for f in left_new}
    return [f for f in new if id(f) in introduced]


def _same_file_key(f: Finding, lines: list[str]) -> Hashable:
    return (f.rule.id, f.message, "" if f.rule.id in _NAMED_RULES else _line(lines, f.line))


def _hunk_key(f: Finding, hunks: dict[int, int]) -> Hashable | None:
    hunk = hunks.get(f.line)
    return None if hunk is None or f.rule.id in _NAMED_RULES else (f.rule.id, hunk)


def _moved_key(f: Finding, lines: list[str]) -> Hashable:
    """Generic lines such as `except:` need their neighbours to be recognised elsewhere."""
    around = tuple(_line(lines, n) for n in range(f.line - 1, f.line + 2))
    return (f.rule.id, f.message, around)
