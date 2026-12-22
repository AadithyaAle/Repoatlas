"""Lint and cleanup queries. Suggestions only: nothing here edits a file or runs a linter."""

import math
from collections import Counter, defaultdict
from typing import Any

from app.engine.findings import SEVERITY_ORDER, Finding
from app.engine.lint_rules import RULES, Category, Severity, lint_rule_draft
from app.engine.types import Language
from app.mcp_server.budget import Page
from app.mcp_server.queries import Json, is_test_path, suggest, tests_for
from app.mcp_server.workspace import Workspace, WorkspaceError

_WEIGHT = {Severity.ERROR: 5.0, Severity.WARNING: 2.0, Severity.INFO: 0.5}
_TEST_FACTOR = 0.25  # the same finding matters less in a test
_MAX_LINES_PER_RULE = 10


def _choices(values: Any) -> str:
    return ", ".join(sorted(values))


def _select(ws: Workspace, path: str, kind: str, severity: str) -> list[Finding]:
    found = ws.findings()
    if path:
        rel = ws.resolve(path)
        if not any(p == rel or p.startswith(f"{rel}/") for p in ws.index().result.files):
            near = suggest(ws.index().result, rel)
            hint = f"; did you mean {', '.join(near)}?" if near else ""
            raise WorkspaceError(f"No indexed source file or folder at {rel}{hint}")
        found = [f for f in found if f.path == rel or f.path.startswith(f"{rel}/")]
    if kind:
        if kind not in RULES and kind not in set(Category):
            raise WorkspaceError(
                f"Unknown kind. Categories: {_choices(Category)}. Rules: {_choices(RULES)}"
            )
        found = [f for f in found if kind in (f.rule.id, f.rule.category)]
    if severity:
        if severity not in set(Severity):
            raise WorkspaceError(f"Unknown severity; use one of: {_choices(Severity)}")
        worst = SEVERITY_ORDER[Severity(severity)]
        found = [f for f in found if SEVERITY_ORDER[f.rule.severity] <= worst]
    return found


def _by_rule(findings: list[Finding]) -> dict[str, Json]:
    """Grouped so that a rule's severity and fix are sent once, not per finding."""
    out: dict[str, Json] = {}
    for f in findings:
        group = out.setdefault(
            f.rule.id, {"severity": f.rule.severity.value, "fix": f.rule.hint, "at": []}
        )
        group["at"].append(f"{f.path}:{f.line} {f.message}")
    return out


def get_findings(ws: Workspace, path: str = "", kind: str = "", severity: str = "") -> Json:
    found = _select(ws, path, kind, severity)
    out: Json = {
        "total": len(found),
        "by_severity": dict(Counter(f.rule.severity.value for f in found)),
        "findings": Page(found, fmt=_by_rule),
    }
    if ws.index().truncated:
        out["note"] = "Only part of the repository is indexed; unused-* findings may be wrong."
    out["next"] = (
        "Suggestions only. Read the code before changing it; suppress a deliberate case with a "
        "`repoatlas-ignore: <rule>` comment."
        if found
        else "Nothing to clean up here."
    )
    return out


def suggest_cleanup_tasks(ws: Workspace, kind: str = "") -> Json:
    """One task per file, ranked by how bad its findings are times how many files depend on it."""
    result = ws.index().result
    by_path: dict[str, list[Finding]] = defaultdict(list)
    for f in _select(ws, "", kind, ""):
        by_path[f.path].append(f)

    def score(path: str) -> float:
        weight = sum(_WEIGHT[f.rule.severity] for f in by_path[path])
        reach = 1 + math.log2(1 + result.metrics[path].in_degree)
        return weight * reach * (_TEST_FACTOR if is_test_path(path) else 1.0)

    def describe(paths: list[str]) -> list[Json]:
        tasks: list[Json] = []
        for path in paths:
            lines: dict[str, list[int | str]] = defaultdict(list)
            for f in by_path[path]:
                lines[f.rule.id].append(f.line)
            for rule, at in lines.items():
                if len(at) > _MAX_LINES_PER_RULE:
                    hidden = len(at) - _MAX_LINES_PER_RULE
                    lines[rule] = [*at[:_MAX_LINES_PER_RULE], f"+{hidden} more"]
            task: Json = {
                "path": path,
                "lines": dict(lines),
                "used_by": result.metrics[path].in_degree,
            }
            if tests := tests_for(result, [path])[:3]:
                task["tests"] = tests
            tasks.append(task)
        return tasks

    ranked = sorted(by_path, key=lambda p: (-score(p), p))
    out: Json = {"tasks": Page(ranked, fmt=describe)}
    out["next"] = (
        "One task per change. get_findings(path) explains the lines. Done when it no longer lists "
        "them, check_change does not fail and the tests pass."
        if ranked
        else "Nothing to clean up."
    )
    return out


def propose_rule(ws: Workspace, rule: str) -> Json:
    if rule not in RULES:
        raise WorkspaceError(f"Unknown rule; use one of: {_choices(RULES)}")
    spec = RULES[rule]
    files = ws.index().result.files
    languages = Counter(
        "python" if files[f.path].language is Language.PYTHON else "js"
        for f in ws.findings()
        if f.rule.id == rule
    )
    out: Json = {"rule": rule, "open_findings": dict(languages), "why": spec.hint}
    if not languages:
        out["next"] = "No open findings, so there is nothing to lock in."
        return out
    out["drafts"] = [lint_rule_draft(spec, python=lang == "python") for lang in sorted(languages)]
    out["next"] = (
        "Draft only: merge it into the project's existing linter config if the user wants it, "
        "after fixing or suppressing the open findings."
    )
    return out
