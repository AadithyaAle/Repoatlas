"""MCP guardrails: the project and its git state are never written, answers fit their budget."""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from app.mcp_server import budget
from app.mcp_server.budget import Page, estimate_tokens, render, view
from app.mcp_server.cli import _parser
from app.mcp_server.server import INSTRUCTIONS, build_server
from app.mcp_server.workspace import Workspace, WorkspaceError

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

MODULES = 150
CALLS: list[tuple[str, dict[str, Any]]] = [
    ("repo_overview", {}),
    ("get_file_context", {"path": "pkg/core.py"}),
    ("blast_radius", {"paths": ["pkg/core.py"]}),
    ("find_tests_for", {"paths": ["pkg/core.py"]}),
    ("find_symbol", {"query": "handler"}),
    ("check_change", {}),
    ("codebase_map", {"write": True}),
    ("get_findings", {}),
    ("suggest_cleanup_tasks", {}),
    ("propose_rule", {"rule": "unused-import"}),
    ("debug_error", {"error": 'File "pkg/core.py", line 1, in core_handler_000\nValueError: x'}),
]


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _module(i: int) -> str:
    return f"pkg/a_rather_long_module_name_{i:03}.py"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """One core file used by many modules and tests, so every list is far over budget."""
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pkg/__init__.py").write_text("")
    (root / "pkg/core.py").write_text(
        "".join(f"def core_handler_{i:03}():\n    pass\n\n\n" for i in range(MODULES))
    )
    for i in range(MODULES):
        (root / _module(i)).write_text(
            f"from pkg.core import core_handler_{i:03}\n\n\ndef handler_{i:03}():\n    pass\n"
        )
        (root / f"tests/test_module_{i:03}.py").write_text(
            f"from {_module(i)[:-3].replace('/', '.')} import handler_{i:03}\n"
        )
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return root


def _snapshot(root: Path) -> dict[str, tuple[int, int, bytes]]:
    """Every path under root, .git included: mode, mtime and content."""
    out: dict[str, tuple[int, int, bytes]] = {}
    for path in [root, *root.rglob("*")]:
        st = path.lstat()
        content = path.read_bytes() if path.is_file() else b""
        out[path.relative_to(root).as_posix()] = (st.st_mode, st.st_mtime_ns, content)
    return out


async def _call(client: Client, tool: str, args: dict[str, Any]) -> str:
    result = await client.call_tool(tool, args)
    assert not result.is_error, result.content
    assert result.structured_content is None  # the answer is not sent twice
    assert len(result.content) == 1
    text: str = result.content[0].text  # type: ignore[union-attr]
    return text


# ------------------------------------------------------------------------- read-only


async def test_no_tool_or_resource_writes_anything(repo: Path) -> None:
    (repo / "pkg/core.py").write_text("from pkg import gone\n")
    (repo / "pkg/untracked.py").write_text("import pkg.core\n")
    future = time.time() + 60  # stat-dirty only: this is what makes `git diff` rewrite the index
    os.utime(repo / _module(0), (future, future))
    before = _snapshot(repo)
    async with Client(build_server(Workspace(repo))) as client:
        assert {t.name for t in (await client.list_tools()).tools} == {name for name, _ in CALLS}
        for tool, args in CALLS:
            await _call(client, tool, args)
        for resource in (await client.list_resources()).resources:
            await client.read_resource(resource.uri)
    assert _snapshot(repo) == before


async def test_opt_in_map_is_the_only_write(repo: Path) -> None:
    before = _snapshot(repo)
    async with Client(build_server(Workspace(repo), allow_map_write=True)) as client:
        for tool, args in CALLS:
            await _call(client, tool, args)
    after = _snapshot(repo)
    assert set(after) - set(before) == {".repoatlas", ".repoatlas/MAP.md"}
    assert {p for p in before if before[p] != after[p]} == {"."}  # root mtime: folder added


@pytest.mark.parametrize(
    "command", ["add", "checkout", "commit", "config", "diff", "gc", "push", "reset", "status"]
)
def test_git_commands_that_can_write_are_refused(repo: Path, command: str) -> None:
    with pytest.raises(WorkspaceError, match="not read-only"):
        Workspace(repo)._git(command)


def test_repo_config_cannot_run_programs(repo: Path, tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    program = f"touch {marker}; cat"
    (repo / ".gitattributes").write_text("*.py filter=x diff=x\n")
    for key in (
        "filter.x.clean",
        "filter.x.process",
        "diff.x.command",
        "diff.x.textconv",
        "diff.external",
    ):
        _git(repo, "config", key, program)
    _git(repo, "config", "filter.x.required", "true")
    _git(repo, "config", "core.fsmonitor", program)
    # A file as new as the index is "racy": git re-reads it through the clean filter to compare.
    index_time = (repo / ".git/index").stat().st_mtime_ns
    os.utime(repo / _module(0), ns=(index_time, index_time))
    (repo / "pkg/core.py").write_text("x = 1\n")
    ws = Workspace(repo)
    assert "pkg/core.py" in ws.changed_files(ws.head() or "")
    assert not marker.exists()


def test_inherited_git_variables_are_ignored(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server started from a git hook inherits GIT_DIR and GIT_INDEX_FILE."""
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "other"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "index"))
    monkeypatch.setenv("GIT_TRACE", str(tmp_path / "trace"))
    ws = Workspace(repo)
    assert ws.is_git and ws.changed_files(ws.head() or "") == []
    assert not (tmp_path / "trace").exists()


def test_changed_files_compares_content(repo: Path) -> None:
    ws = Workspace(repo)
    head = ws.head() or ""
    future = time.time() + 60
    os.utime(repo / _module(0), (future, future))
    crlf = (repo / _module(1)).read_bytes().replace(b"\n", b"\r\n")
    (repo / _module(1)).write_bytes(crlf)  # what core.autocrlf checks out
    assert ws.changed_files(head) == []
    (repo / _module(2)).write_text("x = 1\n")
    (repo / _module(3)).unlink()
    (repo / "pkg/staged.py").write_text("")
    _git(repo, "add", "pkg/staged.py")
    (repo / "pkg/new.py").write_text("")
    assert ws.changed_files(head) == [_module(2), _module(3), "pkg/new.py", "pkg/staged.py"]


def test_root_in_a_subdirectory_of_the_git_repo(repo: Path) -> None:
    ws = Workspace(repo / "pkg")
    (repo / "pkg/core.py").write_text("x = 1\n")
    head = ws.head() or ""
    assert ws.changed_files(head) == ["core.py"]
    assert "core.py" in ws.base_index(head).result.files


# --------------------------------------------------------------------- token budget


@pytest.mark.parametrize("max_tokens", [300, 1500, 4000])
async def test_every_answer_fits_its_budget(repo: Path, max_tokens: int) -> None:
    for i in range(MODULES):
        (repo / _module(i)).write_text(f"import pkg.core\nimport {_module(i - 1)[:-3]}\n(\n")
    async with Client(build_server(Workspace(repo), max_tokens=max_tokens)) as client:
        for tool, args in CALLS:
            call = args if tool == "codebase_map" else {**args, "limit": 10_000}
            text = await _call(client, tool, call)
            assert estimate_tokens(text) <= min(max_tokens, budget.TOOL_CAPS[tool]), tool
            assert "error" not in json.loads(text), tool
        for resource in (await client.list_resources()).resources:
            contents = (await client.read_resource(resource.uri)).contents
            assert estimate_tokens(contents[0].text) <= max_tokens or "guide" in str(resource.uri)  # type: ignore[union-attr]


async def test_many_new_findings_fit_the_budget(repo: Path) -> None:
    for i in range(MODULES):
        path = repo / _module(i)
        path.write_text(f"import json\n{path.read_text()}")
    async with Client(build_server(Workspace(repo), max_tokens=600)) as client:
        text = await _call(client, "check_change", {"limit": 100})
    assert estimate_tokens(text) <= 600
    out = json.loads(text)
    shown = out["new_findings"]["unused-import"]["at"]
    assert len(shown) + out["new_findings_more"] == MODULES


async def test_truncation_is_announced(repo: Path) -> None:
    async with Client(build_server(Workspace(repo), max_tokens=300)) as client:
        text = await _call(client, "find_symbol", {"query": "handler", "limit": 100})
    out = json.loads(text)
    shown = len(out["matches"])
    assert 0 < shown < 100
    assert out["matches_more"] == 2 * MODULES - shown
    assert out["more_available"] == (
        f"call again with offset={shown} (shortened to fit 300 tokens)"
    )


@pytest.mark.parametrize(
    ("tool", "args", "key", "total"),
    [
        ("find_symbol", {"query": "handler"}, "matches", 2 * MODULES),
        ("find_tests_for", {"paths": ["pkg/core.py"]}, "tests", MODULES),
        ("get_file_context", {"path": "pkg/core.py"}, "imported_by", MODULES),
        ("blast_radius", {"paths": ["pkg/core.py"]}, "by_depth", 2 * MODULES),
    ],
)
async def test_following_offsets_yields_every_item_once(
    repo: Path, tool: str, args: dict[str, Any], key: str, total: int
) -> None:
    seen: list[str] = []
    offset = 0
    async with Client(build_server(Workspace(repo), max_tokens=600)) as client:
        for _ in range(total):
            out = json.loads(await _call(client, tool, {**args, "limit": 100, "offset": offset}))
            page = out.get(key, [])
            items = [p for ps in page.values() for p in ps] if isinstance(page, dict) else page
            seen += [json.dumps(i) for i in items]
            if "more_available" not in out:
                break
            offset = int(out["more_available"].split("offset=")[1].split()[0])
    assert len(seen) == len(set(seen)) == total


async def test_errors_and_echoed_input_are_short(repo: Path) -> None:
    async with Client(build_server(Workspace(repo))) as client:
        bad = await client.call_tool("get_file_context", {"path": "../" + "x" * 50_000})
        assert bad.is_error and len(bad.content[0].text) < 500  # type: ignore[union-attr]
        assert len(await _call(client, "find_symbol", {"query": "x" * 50_000})) < 500


async def test_fixed_cost_of_connecting_is_small(repo: Path) -> None:
    """Tool schemas and instructions sit in the agent's context for the whole session."""
    async with Client(build_server(Workspace(repo))) as client:
        tools = (await client.list_tools()).tools
    schemas = "".join(t.model_dump_json(exclude_none=True, by_alias=True) for t in tools)
    assert estimate_tokens(schemas + INSTRUCTIONS) < 2_200


def test_render_holds_the_cap_on_hostile_data() -> None:
    data = {
        "names": Page(["n" * 5_000] * 50),
        "nested": {"more": Page(["é" * 5_000] * 50)},
        "text": "t" * 50_000,
    }
    assert estimate_tokens(render(data, max_tokens=300, limit=50)) <= 300
    unshrinkable = {f"key{i}": "v" * 100 for i in range(500)}
    assert "does not fit" in render(unshrinkable, max_tokens=300)


def test_capped_pages_show_only_on_the_first_page() -> None:
    data = {"a": Page(list(range(5))), "examples": Page(list(range(9)), cap=3)}
    assert view(data, 4) == {
        "a": [0, 1, 2, 3],
        "a_more": 1,
        "examples": [0, 1, 2],
        "examples_more": 6,
        "more_available": "call again with offset=4",
    }
    assert view(data, 4, 4) == {"a": [4]}


def test_cli_budget_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REPOATLAS_MAX_TOKENS", raising=False)
    monkeypatch.delenv("REPOATLAS_ALLOW_MAP_WRITE", raising=False)
    defaults = _parser().parse_args([])
    assert defaults.max_tokens == budget.DEFAULT_MAX_TOKENS
    assert defaults.allow_map_write is False
    assert _parser().parse_args(["--max-tokens", "800"]).max_tokens == 800
    for bad in ("0", "299", "1000000", "x"):
        with pytest.raises(SystemExit):
            _parser().parse_args(["--max-tokens", bad])
    monkeypatch.setenv("REPOATLAS_MAX_TOKENS", "700")
    assert _parser().parse_args([]).max_tokens == 700
