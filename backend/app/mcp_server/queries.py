"""Pure queries over an `Index`. Every function returns a dict that `budget.render` serialises.

Conventions for every response:
- lists that can grow with the repository are `Page`s, so the budget layer can cut them
- `next` says what the agent should do with the answer
"""

import difflib
import posixpath
import re
from collections import Counter
from typing import Any

from app.engine.findings import SEVERITY_ORDER, Finding
from app.engine.findings_diff import new_findings
from app.engine.graph_algorithms import blast_radius, risk_level
from app.engine.lint_rules import Severity
from app.engine.pipeline import imports_of_missing
from app.engine.types import AnalysisResult, BlastRadiusResult, FileRole
from app.mcp_server.budget import Page, clip
from app.mcp_server.workspace import Index, Workspace, WorkspaceError

Json = dict[str, Any]

_TEST_DIR = re.compile(r"(^|/)(tests?|__tests__|spec|e2e)/")
_TEST_FILE = re.compile(
    r"(^test_.*\.py$)|(_test\.py$)|(\.(test|spec)\.[cm]?[jt]sx?$)|(^conftest\.py$)"
    r"|(^tests?_.*\.(c|cc|cpp|cxx)$)|(_(unit)?tests?\.(c|cc|cpp|cxx)$)"
)
_RISK_CANDIDATES = 200  # blast radius is O(V+E) per file; only score the likeliest files
_ROLE_HINTS: dict[FileRole, str] = {
    FileRole.GOD_MODULE: "High fan-in and fan-out: avoid adding more here; prefer a new module.",
    FileRole.CORE_UTILITY: "Many files depend on this: keep its API stable; run dependents' tests.",
    FileRole.ENTRY_POINT: "Nothing imports this: it is a root (app, CLI, page, test or script).",
    FileRole.ISOLATED: "No internal imports either way: may be dead code or dynamically loaded.",
}


def is_test_path(path: str) -> bool:
    """Any file that belongs to the test suite (tests, fixtures, factories, conftest)."""
    return bool(_TEST_DIR.search(path) or _TEST_FILE.search(posixpath.basename(path)))


def is_runnable_test(path: str) -> bool:
    """A file a test runner collects: `test_*.py`, `*_test.py`, `*.test.ts`, `__tests__/*`."""
    base = posixpath.basename(path)
    return base != "conftest.py" and bool(_TEST_FILE.search(base) or "__tests__/" in path)


def _cycle(cycle: list[str]) -> list[str]:
    """A cycle can span hundreds of files; the first few are enough to find it."""
    return cycle if len(cycle) <= 8 else [*cycle[:8], f"+{len(cycle) - 8} files"]


def _stem(path: str) -> str:
    base = posixpath.basename(path)
    for suffix in (".test", ".spec"):
        base = base.replace(suffix, "")
    stem = posixpath.splitext(base)[0]
    stem = stem.removeprefix("test_").removesuffix("_unittest").removesuffix("_test")
    return "" if stem in {"index", "__init__", "main", "conftest"} else stem.lower()


def _risk(result: AnalysisResult, path: str) -> BlastRadiusResult:
    return blast_radius(result.graph, path)


def riskiest(result: AnalysisResult, k: int) -> list[Json]:
    metrics = result.metrics
    ranked = sorted(metrics, key=lambda p: (-metrics[p].in_degree, -metrics[p].pagerank, p))
    scored = [_risk(result, p) for p in ranked[:_RISK_CANDIDATES] if metrics[p].in_degree]
    scored.sort(key=lambda r: (-r.risk_score, r.target))
    return [
        {"path": r.target, "risk": r.risk_score, "level": risk_level(r.risk_score)}
        for r in scored[:k]
    ]


def _layout(paths: list[str]) -> list[Json]:
    dirs: Counter[str] = Counter()
    for path in paths:
        parts = path.split("/")
        dirs[
            "/".join(parts[:2]) + "/"
            if len(parts) > 2
            else (parts[0] + "/" if len(parts) > 1 else ".")
        ] += 1
    return [{"dir": d, "files": n} for d, n in dirs.most_common()]


def overview(index: Index, head: str | None, dirty: int | None) -> Json:
    result = index.result
    metrics = result.metrics
    nodes = result.graph.nodes
    languages = Counter(f.language.value for f in result.files.values())
    non_test = [p for p in nodes if not is_test_path(p)]
    entry = sorted(
        (p for p in non_test if metrics[p].role is FileRole.ENTRY_POINT),
        key=lambda p: (-metrics[p].out_degree, p),
    )
    core = sorted(non_test, key=lambda p: (-metrics[p].pagerank, p))
    god = [p for p in core if metrics[p].role is FileRole.GOD_MODULE]
    out: Json = {
        "commit": head,
        "uncommitted_files": dirty,
        "files": len(nodes),
        "test_files": len(nodes) - len(non_test),
        "languages": dict(languages.most_common()),
        "edges": len(result.graph.edges),
        "layout": Page(_layout(nodes), announce=False),
    }
    if index.truncated:
        out["truncated"] = f"indexed {len(nodes)} of {index.total_source_files} source files"
    out["entry_points"] = Page(entry)
    out["core_files"] = Page(
        [{"path": p, "role": metrics[p].role.value, "used_by": metrics[p].in_degree} for p in core],
        announce=False,
    )
    out["god_modules"] = Page(god)
    out["riskiest"] = Page(riskiest(result, 5), cap=5, announce=False)
    cycles = result.cycles.cycles
    out["cycles"] = len(cycles)
    if cycles:
        out["cycle_examples"] = Page([_cycle(c) for c in cycles], cap=3, announce=False)
    out["imports"] = {"unresolved": result.unresolved_imports, "external": result.external_imports}
    out["next"] = (
        "Read core_files first. Call get_file_context(path) before editing a file and "
        "check_change() after editing."
    )
    return out


def suggest(result: AnalysisResult, path: str) -> list[str]:
    nodes = result.graph.nodes
    base = posixpath.basename(path)
    by_name = [n for n in nodes if posixpath.basename(n) == base]
    return (by_name or difflib.get_close_matches(path, nodes, n=5, cutoff=0.5))[:5]


def _unknown(index: Index, ws: Workspace | None, path: str) -> Json:
    out: Json = {"path": path, "error": "not in the dependency graph"}
    if ws is not None and (ws.root / path).is_file():
        out["reason"] = "file exists but is not a supported source file (py, js, jsx, ts, tsx)"
    else:
        out["did_you_mean"] = suggest(index.result, path)
    return out


def tests_for(result: AnalysisResult, paths: list[str]) -> list[str]:
    """Tests that import the paths (directly or transitively), nearest first, then tests whose
    file name matches a path's name."""
    depth: dict[str, int] = {}
    for path in paths:
        if path not in result.graph.reverse_adjacency:
            continue
        if is_runnable_test(path):
            depth[path] = 0
        for dep, d in _risk(result, path).depth_by_path.items():
            if is_runnable_test(dep):
                depth[dep] = min(d, depth.get(dep, d))
    found = sorted(depth, key=lambda p: (depth[p], p))
    stems = {s for p in paths if (s := _stem(p))}
    if stems:
        found += sorted(
            n
            for n in result.graph.nodes
            if n not in depth and is_runnable_test(n) and _stem(n) in stems
        )
    return found


def file_context(index: Index, ws: Workspace | None, path: str) -> Json:
    result = index.result
    if path not in result.metrics:
        return _unknown(index, ws, path)
    m = result.metrics[path]
    parsed = result.files[path]
    br = _risk(result, path)
    rank = sorted(result.metrics, key=lambda p: (-result.metrics[p].pagerank, p)).index(path) + 1
    out: Json = {
        "path": path,
        "language": parsed.language.value,
        "loc": parsed.loc,
        "role": m.role.value,
        "importance_rank": f"{rank}/{len(result.metrics)}",
    }
    out["imports"] = Page([t for t in result.graph.adjacency[path] if t != path])
    out["imported_by"] = Page(br.direct_dependents)
    out["transitive_dependents"] = len(br.transitive_dependents)
    out["risk"] = {
        "score": br.risk_score,
        "level": risk_level(br.risk_score),
        "impact_pct": br.impact_percentage,
    }
    symbols: Json = {}
    for key, values in (
        ("exports", parsed.exports),
        ("classes", parsed.classes),
        ("functions", parsed.functions),
    ):
        if values:
            symbols[key] = Page(list(values))
    if symbols:
        out["symbols"] = symbols
    if m.is_circular:
        out["in_cycles"] = Page([_cycle(c) for c in result.cycles.cycles if path in c], cap=2)
    out["tests"] = Page(tests_for(result, [path]))
    if parsed.parse_warning:
        out["parse_warning"] = parsed.parse_warning
    if hint := _ROLE_HINTS.get(m.role):
        out["hint"] = hint
    return out


def _by_depth(pairs: list[tuple[int, str]]) -> dict[str, list[str]]:
    layers: dict[str, list[str]] = {}
    for d, path in pairs:
        layers.setdefault(str(d), []).append(path)
    return layers


def blast(index: Index, paths: list[str]) -> Json:
    result = index.result
    known = [p for p in paths if p in result.graph.reverse_adjacency]
    unknown = [p for p in paths if p not in result.graph.reverse_adjacency]
    depth: dict[str, int] = {}
    worst = 0.0
    for path in known:
        br = _risk(result, path)
        worst = max(worst, br.risk_score)
        for dep, d in br.depth_by_path.items():
            depth[dep] = min(d, depth.get(dep, d))
    for path in known:
        depth.pop(path, None)
    total = len(result.graph.nodes)
    out: Json = {
        "targets": Page(known, cap=10),
        "impacted": len(depth),
        "impact_pct": round(len(depth) / (total - 1) * 100, 2) if total > 1 else 0.0,
        "risk_level": risk_level(worst),
    }
    out["by_depth"] = Page(sorted((d, dep) for dep, d in depth.items()), fmt=_by_depth)
    out["tests_to_run"] = Page(tests_for(result, known))
    if unknown:
        out["not_in_graph"] = Page(unknown, cap=20)
    return out


def findings_by_rule(findings: list[Finding]) -> dict[str, Json]:
    """Grouped so that a rule's severity and fix are sent once, not per finding."""
    out: dict[str, Json] = {}
    for f in findings:
        group = out.setdefault(
            f.rule.id, {"severity": f.rule.severity.value, "fix": f.rule.hint, "at": []}
        )
        group["at"].append(f"{f.path}:{f.line} {f.message}")
    return out


def _introduced(ws: Workspace, base_sha: str, changed: set[str]) -> list[Finding]:
    """Findings the working tree has and `base_sha` did not, worst first."""
    cur, old = ws.index(), ws.base_index(base_sha)
    found = new_findings(
        ws.base_findings(base_sha),
        ws.findings(),
        old.sources,
        cur.sources,
        frozenset(p for p, f in old.result.files.items() if f.parse_warning),
    )
    unread = set(old.skipped)  # no old text to compare with
    found = [f for f in found if f.path not in unread]
    # An edit can also leave dead code in a file it did not touch. That is only certain when both
    # sides were read in full: a file left out, or one that no longer parses, hides uses.
    partial = (
        cur.truncated
        or old.truncated
        or set(cur.skipped) != unread
        or any(p in changed and f.parse_warning for p, f in cur.result.files.items())
    )
    return [f for f in found if f.path in changed] if partial else found


def _edge_set(result: AnalysisResult) -> set[tuple[str, str]]:
    return {(e.source, e.target) for e in result.graph.edges}


def check_change(ws: Workspace, base: str) -> Json:
    base_sha = ws.resolve_ref(base)
    changed = ws.changed_files(base_sha)
    index = ws.index()
    cur = index.result
    old = ws.base_index(base_sha).result
    changed_set = set(changed)
    in_graph = [p for p in changed if p in cur.metrics]
    deleted = [p for p in changed if p in old.metrics and p not in cur.metrics]

    old_cycles = {tuple(c) for c in old.cycles.cycles}
    new_cycles = [c for c in cur.cycles.cycles if tuple(c) not in old_cycles]
    cur_cycles = {tuple(c) for c in cur.cycles.cycles}
    fixed_cycles = sum(1 for c in old_cycles if c not in cur_cycles)

    old_edges, cur_edges = _edge_set(old), _edge_set(cur)
    added = sorted(e for e in cur_edges - old_edges if e[0] in changed_set)
    removed = sorted(e for e in old_edges - cur_edges if e[0] in changed_set)
    broken = [
        f"{src} -> {dst}" for src, dst in imports_of_missing(cur.files, index.configs, set(deleted))
    ]
    new_warnings = {
        p: cur.files[p].parse_warning
        for p in in_graph
        if cur.files[p].parse_warning and not (p in old.files and old.files[p].parse_warning)
    }
    became_god = [
        p
        for p in in_graph
        if cur.metrics[p].role is FileRole.GOD_MODULE
        and not (p in old.metrics and old.metrics[p].role is FileRole.GOD_MODULE)
    ]
    unresolved_delta = cur.unresolved_imports - old.unresolved_imports

    problems: list[str] = []
    if new_cycles:
        problems.append(f"{len(new_cycles)} new import cycle(s)")
    if new_warnings:
        problems.append(f"{len(new_warnings)} file(s) with new syntax errors")
    if broken:
        problems.append(f"{len(broken)} import(s) of deleted files")
    introduced = _introduced(ws, base_sha, changed_set)
    notable = sum(
        SEVERITY_ORDER[f.rule.severity] <= SEVERITY_ORDER[Severity.WARNING] for f in introduced
    )
    warnings: list[str] = []
    if unresolved_delta > 0:
        warnings.append(f"{unresolved_delta} more unresolved internal import(s): check paths")
    if became_god:
        warnings.append(f"{len(became_god)} file(s) became GOD_MODULE")
    if notable:
        warnings.append(f"{notable} new lint finding(s)")

    out: Json = {
        "base": base_sha[:12],
        "result": "fail" if problems else ("warn" if warnings else "pass"),
        "summary": "; ".join(problems + warnings) or "no structural regressions",
    }
    out["changed_files"] = Page(changed)
    if new_cycles:
        out["new_cycles"] = Page([_cycle(c) for c in new_cycles], cap=3)
    if fixed_cycles:
        out["fixed_cycles"] = fixed_cycles
    if new_warnings:
        out["syntax_errors"] = Page(list(new_warnings.items()), fmt=dict)
    if broken:
        out["imports_of_deleted_files"] = Page(broken)
    if became_god:
        out["became_god_module"] = Page(became_god)
    if introduced:
        out["new_findings"] = Page(introduced, fmt=findings_by_rule)
    if added:
        out["new_imports"] = Page([f"{s} -> {t}" for s, t in added])
    if removed:
        out["removed_imports"] = Page([f"{s} -> {t}" for s, t in removed])
    radius = blast(ws.index(), in_graph)
    out["blast_radius"] = {
        "impacted": radius["impacted"],
        "risk_level": radius["risk_level"],
    }
    out["tests_to_run"] = radius["tests_to_run"]
    out["next"] = (
        "Fix every problem, then call check_change again."
        if problems
        else "Look at new_findings (suggestions; this edit introduced them), then run tests_to_run."
        if introduced
        else "Run tests_to_run, then open the PR."
    )
    return out


def search_symbols(index: Index, query: str) -> Json:
    q = query.strip().lower()
    if not q:
        raise WorkspaceError("Empty query")
    hits: list[tuple[int, str, str, str]] = []
    for path, parsed in index.result.files.items():
        seen: set[str] = set()
        for kind, names in (
            ("class", parsed.classes),
            ("function", parsed.functions),
            ("export", parsed.exports),
        ):
            for name in names:
                low = name.lower()
                if q in low and name not in seen:
                    seen.add(name)
                    score = 0 if low == q else (1 if low.startswith(q) else 2)
                    hits.append((score + (1 if is_test_path(path) else 0), path, name, kind))
        if q in path.lower():
            hits.append((3, path, posixpath.basename(path), "file"))
    hits.sort()
    out: Json = {"query": clip(query, 100)}
    out["matches"] = Page([{"path": p, "symbol": n, "kind": k} for _, p, n, k in hits])
    return out
