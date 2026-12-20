"""Pure, token-budgeted views over an `Index`. Every function returns a small JSON-ready dict.

Conventions for every response:
- lists are capped by `limit`; a capped list is followed by `<key>_more: <hidden count>`
- `next` says what the agent should do with the answer
"""

import difflib
import posixpath
import re
from collections import Counter
from typing import Any

from app.engine.graph_algorithms import blast_radius, risk_level
from app.engine.types import AnalysisResult, BlastRadiusResult, FileRole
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


def _cap(out: Json, key: str, items: list[Any], limit: int) -> None:
    out[key] = items[:limit]
    if len(items) > limit:
        out[f"{key}_more"] = len(items) - limit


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


def _layout(paths: list[str], k: int) -> list[Json]:
    dirs: Counter[str] = Counter()
    for path in paths:
        parts = path.split("/")
        dirs[
            "/".join(parts[:2]) + "/"
            if len(parts) > 2
            else (parts[0] + "/" if len(parts) > 1 else ".")
        ] += 1
    return [{"dir": d, "files": n} for d, n in dirs.most_common(k)]


def overview(index: Index, head: str | None, dirty: int | None, limit: int) -> Json:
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
        "layout": _layout(nodes, limit),
    }
    if index.truncated:
        out["truncated"] = f"indexed {len(nodes)} of {index.total_source_files} source files"
    _cap(out, "entry_points", entry, limit)
    out["core_files"] = [
        {"path": p, "role": metrics[p].role.value, "used_by": metrics[p].in_degree}
        for p in core[:limit]
    ]
    _cap(out, "god_modules", god, limit)
    out["riskiest"] = riskiest(result, min(limit, 5))
    cycles = result.cycles.cycles
    out["cycles"] = len(cycles)
    if cycles:
        out["cycle_examples"] = cycles[:3]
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


def tests_for(result: AnalysisResult, paths: list[str], limit: int) -> list[str]:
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
    return found[: max(limit, 0)]


def file_context(index: Index, ws: Workspace | None, path: str, limit: int) -> Json:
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
    _cap(out, "imports", [t for t in result.graph.adjacency[path] if t != path], limit)
    _cap(out, "imported_by", br.direct_dependents, limit)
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
            _cap(symbols, key, list(values), limit * 2)
    if symbols:
        out["symbols"] = symbols
    if m.is_circular:
        out["in_cycles"] = [c for c in result.cycles.cycles if path in c][:2]
    out["tests"] = tests_for(result, [path], limit)
    if parsed.parse_warning:
        out["parse_warning"] = parsed.parse_warning
    if hint := _ROLE_HINTS.get(m.role):
        out["hint"] = hint
    return out


def blast(index: Index, paths: list[str], limit: int) -> Json:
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
        "targets": known,
        "impacted": len(depth),
        "impact_pct": round(len(depth) / (total - 1) * 100, 2) if total > 1 else 0.0,
        "risk_level": risk_level(worst),
    }
    by_depth: dict[int, list[str]] = {}
    for dep, d in sorted(depth.items(), key=lambda kv: (kv[1], kv[0])):
        by_depth.setdefault(d, []).append(dep)
    layers: Json = {}
    budget = limit
    for d, items in by_depth.items():
        shown = items[: max(budget, 0)]
        budget -= len(shown)
        layers[str(d)] = shown + (
            [f"+{len(items) - len(shown)} more"] if len(shown) < len(items) else []
        )
    out["by_depth"] = layers
    out["tests_to_run"] = tests_for(result, known, limit)
    if unknown:
        out["not_in_graph"] = unknown
    return out


def _edge_set(result: AnalysisResult) -> set[tuple[str, str]]:
    return {(e.source, e.target) for e in result.graph.edges}


def check_change(ws: Workspace, base: str, limit: int) -> Json:
    base_sha = ws.resolve_ref(base)
    changed = ws.changed_files(base_sha)
    cur = ws.index().result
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
    broken = sorted(
        f"{src} -> {dst}" for src, dst in old_edges if dst in deleted and src in cur.metrics
    )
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
    warnings: list[str] = []
    if unresolved_delta > 0:
        warnings.append(f"{unresolved_delta} more unresolved internal import(s): check paths")
    if became_god:
        warnings.append(f"{len(became_god)} file(s) became GOD_MODULE")

    out: Json = {
        "base": base_sha[:12],
        "result": "fail" if problems else ("warn" if warnings else "pass"),
        "summary": "; ".join(problems + warnings) or "no structural regressions",
    }
    _cap(out, "changed_files", changed, limit)
    if new_cycles:
        _cap(out, "new_cycles", new_cycles, 3)
    if fixed_cycles:
        out["fixed_cycles"] = fixed_cycles
    if new_warnings:
        out["syntax_errors"] = new_warnings
    if broken:
        _cap(out, "imports_of_deleted_files", broken, limit)
    if became_god:
        out["became_god_module"] = became_god
    if added:
        _cap(out, "new_imports", [f"{s} -> {t}" for s, t in added], limit)
    if removed:
        _cap(out, "removed_imports", [f"{s} -> {t}" for s, t in removed], limit)
    radius = blast(ws.index(), in_graph, limit)
    out["blast_radius"] = {
        "impacted": radius["impacted"],
        "risk_level": radius["risk_level"],
    }
    out["tests_to_run"] = radius["tests_to_run"]
    out["next"] = (
        "Fix every problem, then call check_change again."
        if problems
        else "Run tests_to_run, then open the PR."
    )
    return out


def search_symbols(index: Index, query: str, limit: int) -> Json:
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
    out: Json = {"query": query}
    _cap(
        out,
        "matches",
        [{"path": p, "symbol": n, "kind": k} for _, p, n, k in hits],
        limit,
    )
    return out
