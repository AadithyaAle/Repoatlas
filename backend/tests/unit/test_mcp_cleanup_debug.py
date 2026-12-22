"""The cleanup and debugging tools, queried against a small git repository."""

import shutil
import subprocess
from pathlib import Path

import pytest
from mcp import Client

from app.mcp_server.budget import view
from app.mcp_server.cleanup import get_findings, propose_rule, suggest_cleanup_tasks
from app.mcp_server.debug import debug_error
from app.mcp_server.server import build_server
from app.mcp_server.workspace import Workspace, WorkspaceError

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

FILES = {
    "pkg/__init__.py": "",
    "pkg/core.py": (
        "import os\n\n\ndef load(key):\n    if not key:\n"
        '        raise ValueError(f"user {key} was not found")\n    return {}[key]\n'
    ),
    "pkg/api.py": (
        "import os\nfrom pkg.core import load\n\n\ndef handler():\n    return load('a')\n"
    ),
    "tests/test_core.py": "from pkg.core import load\n\n\ndef test_load():\n    assert load('a')\n",
    "web/a.ts": "import { b } from './b';\nimport { c } from './b';\nb();\n",
    "web/b.ts": "export const b = () => 1;\nexport const c = 2;\n",
}


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def ws(tmp_path: Path) -> Workspace:
    for rel, content in FILES.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(content)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return Workspace(tmp_path)


def test_findings_are_grouped_and_filtered(ws: Workspace) -> None:
    out = view(get_findings(ws, kind="unused-import"), 20)
    assert out["total"] == 3
    assert out["findings"]["unused-import"]["at"] == [
        "pkg/api.py:1 `os` is imported but never used",
        "pkg/core.py:1 `os` is imported but never used",
        "web/a.ts:2 `c` is imported but never used",
    ]
    assert get_findings(ws, path="web")["total"] == 1
    assert get_findings(ws, severity="error")["total"] == 0
    for bad in ({"path": "nope.py"}, {"path": "../x"}, {"kind": "nope"}, {"severity": "nope"}):
        with pytest.raises(WorkspaceError):
            get_findings(ws, **bad)


def test_findings_follow_edits(ws: Workspace) -> None:
    assert get_findings(ws, path="pkg/api.py")["by_severity"]["warning"] == 1
    (ws.root / "pkg/api.py").write_text(
        "from pkg.core import load\n\n\ndef handler():\n    load(1)\n"
    )
    assert get_findings(ws, path="pkg/api.py")["by_severity"].get("warning", 0) == 0


def test_tasks_rank_by_dependents(ws: Workspace) -> None:
    tasks = view(suggest_cleanup_tasks(ws, "unused-import"), 5)["tasks"]
    assert tasks[0] == {
        "path": "pkg/core.py",
        "lines": {"unused-import": [1]},
        "used_by": 2,
        "tests": ["tests/test_core.py"],
    }


def test_propose_rule_drafts_per_language(ws: Workspace) -> None:
    out = propose_rule(ws, "unused-import")
    assert out["open_findings"] == {"python": 2, "js": 1}
    assert [d["tool"] for d in out["drafts"]] == ["eslint", "ruff"]
    assert "drafts" not in propose_rule(ws, "dynamic-eval")
    with pytest.raises(WorkspaceError):
        propose_rule(ws, "nope")


def test_debug_error_maps_a_trace(ws: Workspace) -> None:
    trace = (
        'Traceback (most recent call last):\n  File "/srv/pkg/api.py", line 6, in handler\n'
        "  File \"/srv/pkg/core.py\", line 7, in load\n    return {}[key]\nKeyError: 'a'\n"
    )
    (ws.root / "pkg/api.py").write_text(FILES["pkg/api.py"] + "\n")
    out = view(debug_error(ws, trace), 10)
    assert out["message"] == "KeyError: 'a'"
    assert out["start_here"]["at"] == "pkg/core.py:7"
    assert out["start_here"]["in"] == "load"
    assert "7>     return {}[key]" in out["start_here"]["code"]
    assert out["frames"] == ["pkg/core.py:7 load", "pkg/api.py:6 handler (uncommitted changes)"]
    assert out["callers"] == ["pkg/api.py:6", "tests/test_core.py:5"]
    assert out["tests"] == ["tests/test_core.py"]


def test_debug_error_starts_at_the_code_under_test(ws: Workspace) -> None:
    trace = "tests/test_core.py:5: in test_load\n    load('a')\npkg/core.py:6: ValueError\n"
    assert debug_error(ws, trace)["start_here"]["at"] == "pkg/core.py:6"


def test_debug_error_without_a_trace_finds_the_message(ws: Workspace) -> None:
    out = view(debug_error(ws, "ValueError: user 42 was not found"), 5)
    assert out["message_sources"][0].startswith("pkg/core.py:6 raise ValueError")
    assert "start_here" not in out


def test_debug_error_reports_stale_and_unknown(ws: Workspace) -> None:
    assert "stale" in debug_error(ws, 'File "pkg/core.py", line 900, in load')["start_here"]
    assert "Nothing here matches" in debug_error(ws, "zzz")["next"]
    outside = debug_error(ws, 'File "/usr/lib/python3.12/json/decoder.py", line 3, in x')
    assert outside["frames_outside_repo"] == 1
    with pytest.raises(WorkspaceError):
        debug_error(ws, "  ")


async def test_paths_tools_work_through_the_server(ws: Workspace) -> None:
    async with Client(build_server(ws)) as client:
        for tool in ("blast_radius", "find_tests_for"):
            result = await client.call_tool(tool, {"paths": ["pkg/core.py"]})
            assert not result.is_error
            assert "tests/test_core.py" in result.content[0].text  # type: ignore[union-attr]
        bad = await client.call_tool("get_findings", {"kind": "nope"})
        assert bad.is_error


def test_debug_error_falls_back_to_the_function_named_in_the_trace(ws: Workspace) -> None:
    """Bundled JS often reports a line outside the function it names."""
    out = view(debug_error(ws, "TypeError: x\n    at b (webpack-internal:///./web/b.ts:2:1)"), 5)
    assert out["start_here"]["in"] == "b"
    assert out["callers"] == ["web/a.ts:3"]
