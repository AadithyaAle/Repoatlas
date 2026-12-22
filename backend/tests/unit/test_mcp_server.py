"""MCP server: workspace safety, compact queries and the git-based change check."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from mcp import Client

from app.engine.pipeline import analyze_sources, imports_of_missing
from app.mcp_server import agent_map, queries
from app.mcp_server.budget import view
from app.mcp_server.cli import main as cli_main
from app.mcp_server.server import build_server
from app.mcp_server.workspace import Workspace, WorkspaceError

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

FILES = {
    "pkg/__init__.py": "",
    "pkg/core.py": "def helper():\n    return 1\n\n\nclass Store:\n    pass\n",
    "pkg/service.py": "from pkg.core import helper\n\n\ndef run():\n    return helper()\n",
    "pkg/api.py": "from pkg.service import run\n",
    "main.py": "from pkg.api import run\n",
    "tests/test_core.py": "from pkg.core import helper\n",
    "web/src/util.ts": "export const add = (a: number, b: number) => a + b;\n",
    "web/src/app.ts": "import { add } from './util';\nexport default add(1, 2);\n",
    "node_modules/lib/index.js": "module.exports = 1;\n",
    "README.md": "# demo\n",
}


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    for rel, content in FILES.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    (tmp_path / ".gitignore").write_text("node_modules/\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return tmp_path


def test_resolve_rejects_escapes(repo: Path) -> None:
    ws = Workspace(repo)
    assert ws.resolve("./pkg/core.py") == "pkg/core.py"
    assert ws.resolve(str(repo / "main.py")) == "main.py"
    for bad in ("../etc/passwd", "pkg/../../x", "/etc/passwd", "", "."):
        with pytest.raises(WorkspaceError):
            ws.resolve(bad)


def test_resolve_rejects_symlink_escape(
    repo: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    (repo / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(WorkspaceError):
        Workspace(repo).resolve("link/secret.py")


def test_invalid_ref_is_refused(repo: Path) -> None:
    ws = Workspace(repo)
    for bad in ("--output=/tmp/x", "-p", "a b", ""):
        with pytest.raises(WorkspaceError):
            ws.resolve_ref(bad)


def test_index_skips_ignored_dirs_and_caches(repo: Path) -> None:
    ws = Workspace(repo)
    first = ws.index()
    assert "node_modules/lib/index.js" not in first.result.files
    assert "web/src/app.ts" in first.result.files
    assert ws.index() is first  # nothing changed -> cached
    (repo / "pkg/extra.py").write_text("from pkg.core import Store\n")
    assert "pkg/extra.py" in ws.index().result.files  # untracked files are indexed


def test_index_without_git(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("import b\n")
    (tmp_path / "b.py").write_text("")
    ws = Workspace(tmp_path)
    assert not ws.is_git
    assert ws.head() is None
    assert set(ws.index().result.files) == {"a.py", "b.py"}


def test_file_context_and_tests(repo: Path) -> None:
    ws = Workspace(repo)
    ctx = view(queries.file_context(ws.index(), ws, "pkg/core.py"), 10)
    assert ctx["imported_by"] == ["pkg/service.py", "tests/test_core.py"]
    assert ctx["transitive_dependents"] == 2  # api.py, main.py
    assert ctx["symbols"]["functions"] == ["helper"]
    assert ctx["tests"] == ["tests/test_core.py"]

    missing = view(queries.file_context(ws.index(), ws, "core.py"), 10)
    assert missing["did_you_mean"] == ["pkg/core.py"]
    unsupported = view(queries.file_context(ws.index(), ws, "README.md"), 10)
    assert "not a supported source file" in unsupported["reason"]


def test_caps_are_announced(repo: Path) -> None:
    ws = Workspace(repo)
    ctx = view(queries.file_context(ws.index(), ws, "pkg/core.py"), 1)
    assert ctx["imported_by"] == ["pkg/service.py"]
    assert ctx["imported_by_more"] == 1


def test_blast_radius_union(repo: Path) -> None:
    out = view(queries.blast(Workspace(repo).index(), ["pkg/core.py", "nope.py"]), 20)
    assert out["by_depth"]["1"] == ["pkg/service.py", "tests/test_core.py"]
    assert out["by_depth"]["3"] == ["main.py"]
    assert out["tests_to_run"] == ["tests/test_core.py"]
    assert out["not_in_graph"] == ["nope.py"]


def test_search_symbols(repo: Path) -> None:
    out = view(queries.search_symbols(Workspace(repo).index(), "help"), 5)
    assert out["matches"][0] == {"path": "pkg/core.py", "symbol": "helper", "kind": "function"}


def test_check_change_pass_then_fail_on_cycle(repo: Path) -> None:
    ws = Workspace(repo)
    clean = view(queries.check_change(ws, "HEAD"), 10)
    assert clean["result"] == "pass"
    assert clean["changed_files"] == []

    (repo / "pkg/core.py").write_text("from pkg.api import run\n\n\ndef helper():\n    return 1\n")
    out = view(queries.check_change(ws, "HEAD"), 10)
    assert out["result"] == "fail"
    assert out["changed_files"] == ["pkg/core.py"]
    assert out["new_cycles"]
    assert "pkg/core.py -> pkg/api.py" in out["new_imports"]
    assert out["tests_to_run"] == ["tests/test_core.py"]


def test_check_change_reports_only_findings_the_edit_introduced(repo: Path) -> None:
    old = "import os\nfrom pkg.core import helper\n\n\ndef run():\n    return helper()\n"
    (repo / "pkg/service.py").write_text(old)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "unused import")
    ws = Workspace(repo)
    assert "new_findings" not in queries.check_change(ws, "HEAD")

    (repo / "pkg/service.py").write_text("import json\n" + old + "# note\n")
    out = view(queries.check_change(ws, "HEAD"), 10)
    assert out["result"] == "warn"  # suggestions never fail the check
    assert out["summary"] == "1 new lint finding(s)"
    assert list(out["new_findings"]) == ["unused-import"]
    assert out["new_findings"]["unused-import"]["at"] == [
        "pkg/service.py:1 `json` is imported but never used"
    ]

    (repo / "pkg/service.py").write_text(old + "\n\ndef later():\n    pass\n")
    out = view(queries.check_change(ws, "HEAD"), 10)
    assert out["result"] == "pass"  # info only: `later` may simply not be wired up yet
    assert list(out["new_findings"]) == ["unused-symbol"]


def test_check_change_ignores_other_files_when_the_edit_does_not_parse(repo: Path) -> None:
    (repo / "pkg/service.py").write_text("def run(:\n")
    out = view(queries.check_change(Workspace(repo), "HEAD"), 10)
    assert out["result"] == "fail"
    assert "new_findings" not in out


def test_check_change_flags_imports_of_deleted_files(repo: Path) -> None:
    (repo / "web/src/util.ts").unlink()
    out = view(queries.check_change(Workspace(repo), "HEAD"), 10)
    assert out["result"] == "fail"
    assert out["imports_of_deleted_files"] == ["web/src/app.ts -> web/src/util.ts"]


def test_check_change_accepts_a_rename_once_importers_are_updated(repo: Path) -> None:
    (repo / "pkg/core.py").rename(repo / "pkg/base.py")
    ws = Workspace(repo)
    out = view(queries.check_change(ws, "HEAD"), 10)
    assert out["result"] == "fail"
    assert out["imports_of_deleted_files"] == [
        "pkg/service.py -> pkg/core.py",
        "tests/test_core.py -> pkg/core.py",
    ]

    for rel in ("pkg/service.py", "tests/test_core.py"):
        (repo / rel).write_text(FILES[rel].replace("pkg.core", "pkg.base"))
    out = view(queries.check_change(ws, "HEAD"), 10)
    assert out["result"] == "pass"
    assert "imports_of_deleted_files" not in out


@pytest.mark.parametrize(
    ("files", "missing", "broken"),
    [
        # The import is gone.
        ({"a.py": "x = 1\n"}, "b.py", []),
        # Another file now answers to the same specifier.
        ({"a.ts": "import './b';\n", "b/index.ts": ""}, "b.ts", []),
        ({"a.py": "import b\n", "b/__init__.py": ""}, "b.py", []),
        ({"a.py": "from p import b\n", "p/__init__.py": "", "p/b/__init__.py": ""}, "p/b.py", []),
        # `from p import b` falls back to the package, which may or may not define `b`.
        ({"a.py": "from p import b\n", "p/__init__.py": "def b(): ...\n"}, "p/b.py", []),
        ({"a.py": "from p import b\n", "p/__init__.py": ""}, "p/b.py", ["a.py"]),
        ({"a.py": "from p import b, c\n", "p/c.py": ""}, "p/b.py", ["a.py"]),
        ({"p/__init__.py": "", "p/a.py": "from .b import f\n"}, "p/b.py", ["p/a.py"]),
        # A module with the same name as what is imported from it.
        ({"a.py": "from b import b\n", "b/__init__.py": "from b.x import b\n"}, "b.py", []),
    ],
)
def test_imports_of_missing(files: dict[str, str], missing: str, broken: list[str]) -> None:
    parsed = analyze_sources(files, {}).files
    assert imports_of_missing(parsed, {}, {missing}) == [(path, missing) for path in broken]


async def test_server_tools_end_to_end(repo: Path) -> None:
    async with Client(build_server(Workspace(repo))) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert names == {
            "repo_overview",
            "get_file_context",
            "blast_radius",
            "find_tests_for",
            "find_symbol",
            "check_change",
            "codebase_map",
            "get_findings",
            "suggest_cleanup_tasks",
            "propose_rule",
            "debug_error",
        }
        result = await client.call_tool("repo_overview", {})
        overview = json.loads(result.content[0].text)  # type: ignore[union-attr]
        assert overview["files"] == 8
        assert overview["languages"] == {"python": 6, "typescript": 2}

        bad = await client.call_tool("get_file_context", {"path": "../secret"})
        assert bad.is_error


def test_index_skips_symlinks_and_special_files(
    repo: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside") / "secret.py"
    outside.write_text("def leaked_secret_symbol():\n    pass\n")
    (repo / "pkg/evil.py").symlink_to(outside)
    os.mkfifo(repo / "pkg/fifo.py")
    index = Workspace(repo).index()  # must not block on the FIFO
    assert "pkg/evil.py" not in index.result.files
    assert "pkg/fifo.py" not in index.result.files


def test_map_write_is_limited_and_fresh(repo: Path) -> None:
    ws = Workspace(repo)
    assert agent_map.status(ws, ws.index())["status"] == "missing"
    first = agent_map.write(ws, ws.index(), ws.head())
    assert first["written"] and first["bytes"] <= agent_map.MAX_MAP_BYTES
    text = (repo / agent_map.MAP_PATH).read_text()
    assert text.startswith("<!-- repoatlas-map v1") and "pkg/core.py" in text
    assert sorted(p.name for p in (repo / ".repoatlas").iterdir()) == ["MAP.md"]  # one file
    second = agent_map.write(ws, ws.index(), ws.head())
    assert second["written"] is False  # fresh -> skipped
    assert ws.changed_files(ws.head() or "HEAD") == []  # the map is not a change
    (repo / "pkg/extra.py").write_text("from pkg.core import Store\n")
    assert agent_map.status(ws, ws.index())["status"] == "stale"


def test_map_never_overwrites_foreign_or_symlinked_files(
    repo: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    ws = Workspace(repo)
    (repo / ".repoatlas").mkdir()
    (repo / agent_map.MAP_PATH).write_text("# my own notes\n")
    with pytest.raises(WorkspaceError):
        agent_map.write(ws, ws.index(), ws.head())
    assert (repo / agent_map.MAP_PATH).read_text() == "# my own notes\n"
    (repo / agent_map.MAP_PATH).unlink()
    target = tmp_path_factory.mktemp("elsewhere") / "x.md"
    (repo / agent_map.MAP_PATH).symlink_to(target)
    with pytest.raises(WorkspaceError):
        agent_map.write(ws, ws.index(), ws.head())
    assert not target.exists()


def test_map_names_cannot_inject_markdown(tmp_path: Path) -> None:
    assert agent_map._md("a`b\n-->c") == "a'b --c"


def test_cli_write_map(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cli_main(["--root", str(repo), "--write-map"])
    assert json.loads(capsys.readouterr().out)["written"] is True
    with pytest.raises(SystemExit):
        cli_main(["--root", str(repo / "missing")])


async def test_codebase_map_tool_respects_write_flag(repo: Path) -> None:
    async with Client(build_server(Workspace(repo))) as client:
        out = json.loads(
            (await client.call_tool("codebase_map", {"write": True})).content[0].text  # type: ignore[union-attr]
        )
        assert out["written"] is False and not (repo / agent_map.MAP_PATH).exists()
    async with Client(build_server(Workspace(repo), allow_map_write=True)) as client:
        out = json.loads(
            (await client.call_tool("codebase_map", {"write": True})).content[0].text  # type: ignore[union-attr]
        )
        assert out["written"] is True
        overview = json.loads(
            (await client.call_tool("repo_overview", {})).content[0].text  # type: ignore[union-attr]
        )
        assert overview["map"]["status"] == "fresh"
