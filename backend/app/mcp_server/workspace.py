"""Local working-tree access for the MCP server: list, read, index and diff a checkout.

Read-only by construction. The only subprocess is `git`, restricted to the plumbing commands in
`_GIT_READ_ONLY`, and analysed code is parsed, never executed. Every path a caller supplies goes
through `Workspace.resolve`, which refuses anything outside the configured root.
"""

import hashlib
import os
import posixpath
import re
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from app.engine.findings import Finding, ScanCache, scan
from app.engine.pipeline import analyze_sources
from app.engine.source_filter import SKIP_DIRS, in_skipped_dir, is_config, is_source
from app.engine.types import AnalysisResult

DEFAULT_MAX_FILES = 5000
DEFAULT_MAX_FILE_BYTES = 300_000
_GIT_TIMEOUT_SECONDS = 30
_MAX_HASH_BYTES = 10_000_000
# The only git commands this server can run. `git diff` and `git status` are left out on purpose:
# both may rewrite `.git/index`, and `git diff` can run filters and diff drivers from the config.
_GIT_READ_ONLY = frozenset({"rev-parse", "ls-files", "ls-tree", "cat-file", "diff-index"})
# `git config` can write, so only this exact query is allowed.
_GIT_LIST_FILTERS = ("config", "--null", "--name-only", "--get-regexp", r"^filter\.")
# Inherited GIT_* variables can point git at another repository or index, or make it write trace
# files, so only the ones that locate git and its configuration are kept.
_GIT_ENV_KEPT = re.compile(
    r"^GIT_(EXEC_PATH|CEILING_DIRECTORIES|DISCOVERY_ACROSS_FILESYSTEM"
    r"|CONFIG_(GLOBAL|SYSTEM|NOSYSTEM|COUNT|KEY_\d+|VALUE_\d+))$"
)
# Refs only; no leading dash, so a ref can never be read as a git option.
_SAFE_REF = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/~^@{}-]{0,199}$")


class WorkspaceError(ValueError):
    """A caller error worth reporting back to the agent verbatim (bad path, bad ref...)."""


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k[:4] != "GIT_" or _GIT_ENV_KEPT.match(k)}
    env["GIT_OPTIONAL_LOCKS"] = "0"  # no opportunistic writes to .git
    env["GIT_TERMINAL_PROMPT"] = "0"
    # A partial clone fetches missing objects on read, which would write to .git/objects.
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = "none"  # same, for git older than 2.45
    return env


@dataclass(slots=True)
class Index:
    """One analysis of a set of sources, plus what was left out of it."""

    result: AnalysisResult
    total_source_files: int
    truncated: bool  # more source files than `max_files`
    skipped: list[str] = field(default_factory=list)  # too large or not UTF-8 text
    sources: dict[str, str] = field(default_factory=dict)  # text the analysis was built from
    configs: dict[str, str] = field(default_factory=dict)  # tsconfig and package.json text
    findings: list[Finding] | None = None  # filled on first use by `Workspace.findings`


def _decode(raw: bytes) -> str | None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return None if "\x00" in text else text


def _wanted(path: str) -> tuple[bool, bool]:
    """(is_config, is_source) for a repo-relative path, honouring `SKIP_DIRS`."""
    if in_skipped_dir(path):
        return False, False
    return is_config(path), is_source(path)


def _build_index(
    files: dict[str, bytes], max_files: int, max_file_bytes: int, total: int | None = None
) -> Index:
    sources: dict[str, str] = {}
    configs: dict[str, str] = {}
    skipped: list[str] = []
    for path in sorted(files):
        raw = files[path]
        text = _decode(raw) if len(raw) <= max_file_bytes else None
        if text is None:
            skipped.append(path)
        elif is_config(path):
            configs[path] = text
        else:
            sources[path] = text
    count = total if total is not None else len(sources) + len(skipped)
    return Index(
        result=analyze_sources(sources, configs),
        total_source_files=count,
        truncated=count > max_files,
        skipped=skipped,
        sources=sources,
        configs=configs,
    )


class Workspace:
    def __init__(
        self,
        root: str | Path,
        *,
        max_files: int = DEFAULT_MAX_FILES,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    ) -> None:
        resolved = Path(root).expanduser().resolve()
        if not resolved.is_dir():
            raise WorkspaceError(f"Repository root is not a directory: {root}")
        self.root = resolved
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self._signature: tuple[tuple[str, int, int], ...] | None = None
        self._index: Index | None = None
        self._base_cache: dict[str, Index] = {}
        self._scan_cache: ScanCache = {}
        self.is_git = self._git_ok("rev-parse", "--is-inside-work-tree")

    # ----------------------------------------------------------------- paths
    def resolve(self, path: str) -> str:
        """Normalise a caller path to a repo-relative POSIX path inside the root."""
        raw = path.strip().replace("\\", "/")
        if not raw:
            raise WorkspaceError("Empty path")
        candidate = Path(raw)
        if candidate.is_absolute():
            try:
                raw = candidate.resolve().relative_to(self.root).as_posix()
            except ValueError as exc:
                raise WorkspaceError(f"Path is outside the repository: {path}") from exc
        norm = posixpath.normpath(raw.removeprefix("./"))
        if norm == "." or norm.startswith("../") or norm == "..":
            raise WorkspaceError(f"Path is outside the repository: {path}")
        real = (self.root / norm).resolve()
        if real != self.root and self.root not in real.parents:
            raise WorkspaceError(f"Path is outside the repository: {path}")
        return norm

    # ------------------------------------------------------------------- git
    def _filters_off(self) -> dict[str, str]:
        """Variables that blank every configured clean/smudge filter. `diff-index` re-reads a file
        as new as the index through its filter, which is an arbitrary program (Git LFS's writes
        to .git/lfs)."""
        try:
            out = self._git(*_GIT_LIST_FILTERS)
        except WorkspaceError:
            return {}  # exit code 1: no filters configured
        env = _git_env()
        count = int(env.get("GIT_CONFIG_COUNT") or 0)
        names = {k.rpartition(".")[0] for k in out.decode("utf-8", "surrogateescape").split("\0")}
        overrides: dict[str, str] = {}
        for name in sorted(names - {""}):
            for key, value in (("clean", ""), ("process", ""), ("required", "false")):
                overrides[f"GIT_CONFIG_KEY_{count}"] = f"{name}.{key}"
                overrides[f"GIT_CONFIG_VALUE_{count}"] = value
                count += 1
        return {**overrides, "GIT_CONFIG_COUNT": str(count)}

    def _git(
        self, *args: str, stdin: bytes | None = None, env: dict[str, str] | None = None
    ) -> bytes:
        if not args or (args[0] not in _GIT_READ_ONLY and args != _GIT_LIST_FILTERS):
            raise WorkspaceError("Refusing to run a git command that is not read-only")
        # core.fsmonitor/hooksPath off: a repo's local config must not make us run programs.
        cmd = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
        cmd += ["-C", str(self.root), *args]
        try:
            proc = subprocess.run(  # fixed argv, read-only git subcommands
                cmd,
                input=stdin,
                capture_output=True,
                timeout=_GIT_TIMEOUT_SECONDS,
                check=False,
                env={**_git_env(), **(env or {})},
            )
        except subprocess.TimeoutExpired as exc:
            raise WorkspaceError(f"git {args[0]} timed out") from exc
        if proc.returncode != 0:
            message = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            raise WorkspaceError(f"git {args[0]} failed: {message[0] if message else 'error'}")
        return proc.stdout

    def _git_ok(self, *args: str) -> bool:
        try:
            self._git(*args)
        except (WorkspaceError, OSError, subprocess.SubprocessError):
            return False
        return True

    def head(self) -> str | None:
        if not self.is_git:
            return None
        try:
            return self._git("rev-parse", "HEAD").decode().strip()
        except WorkspaceError:
            return None  # repository without commits yet

    def resolve_ref(self, ref: str) -> str:
        if not self.is_git:
            raise WorkspaceError("Not a git repository; diff-based tools need git")
        if not _SAFE_REF.match(ref):
            raise WorkspaceError(f"Invalid git ref: {ref!r}")
        out = self._git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        return out.decode().strip()

    def changed_files(self, base_sha: str) -> list[str]:
        """Files that differ between `base_sha` and the working tree, untracked included."""
        diff = self._git(
            "diff-index", "--raw", "-z", "--no-abbrev", "--no-renames", "--relative",
            "--ignore-submodules=all", base_sha, "--", env=self._filters_off(),
        ).decode("utf-8", "replace")  # fmt: skip
        fields = diff.split("\0")
        raw: list[str] = []
        for meta, path in zip(fields[::2], fields[1::2], strict=False):
            _, _, old_oid, new_oid, status = meta.split(" ")
            # An all-zero new oid only means the file's timestamp differs from the git index.
            touched = status == "M" and not new_oid.strip("0")
            if not (touched and self._same_content(path, old_oid)):
                raw.append(path)
        untracked = self._git("ls-files", "-z", "--others", "--exclude-standard")
        raw += untracked.decode("utf-8", "replace").split("\0")
        # The generated codebase map is RepoAtlas's own output, not a change to review.
        names = {n for n in raw if n and not n.startswith(".repoatlas/")}
        return sorted(names)

    def _same_content(self, path: str, oid: str) -> bool:
        """Whether a file still hashes to blob `oid`. Done here because the git commands that
        answer this either refresh `.git/index` or run configured filter programs."""
        try:
            st = (self.root / path).lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_HASH_BYTES:
                return False
            data = (self.root / path).read_bytes()
        except OSError:
            return False
        algorithm = "sha1" if len(oid) == 40 else "sha256"
        # Second form: a checkout with core.autocrlf, where the blob has LF line endings.
        return any(
            hashlib.new(algorithm, b"blob %d\0" % len(d) + d, usedforsecurity=False).hexdigest()
            == oid
            for d in (data, data.replace(b"\r\n", b"\n"))
        )

    # ----------------------------------------------------------------- files
    def _list_paths(self) -> list[str]:
        if self.is_git:
            out = self._git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
            return sorted({p for p in out.decode("utf-8", "replace").split("\0") if p})
        paths: list[str] = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            rel_dir = Path(dirpath).relative_to(self.root).as_posix()
            dirnames[:] = [
                d
                for d in dirnames
                if (not d.startswith(".") or d == ".github") and d not in SKIP_DIRS
            ]
            for name in filenames:
                paths.append(name if rel_dir == "." else f"{rel_dir}/{name}")
        return sorted(paths)

    def _candidates(self) -> tuple[list[str], list[str]]:
        """(sources capped to max_files, configs), plus the uncapped source count via len()."""
        sources: list[str] = []
        configs: list[str] = []
        for path in self._list_paths():
            cfg, src = _wanted(path)
            if cfg:
                configs.append(path)
            elif src:
                sources.append(path)
        return sources, configs

    def index(self) -> Index:
        """Analysis of the working tree, rebuilt only when a file's size or mtime changed."""
        sources, configs = self._candidates()
        selected = sources[: self.max_files]
        signature: list[tuple[str, int, int]] = []
        for path in selected + configs:
            try:
                # lstat, not stat: a committed symlink could point at a file outside the repo
                # (an SSH key renamed *.py) and leak it into the agent's context; a FIFO would
                # block read_bytes forever. Only plain files are indexed.
                st = (self.root / path).lstat()
            except OSError:
                continue  # deleted but still in the git index
            if not stat.S_ISREG(st.st_mode):
                continue
            signature.append((path, st.st_mtime_ns, st.st_size))
        key = tuple(signature)
        if self._index is not None and key == self._signature:
            return self._index
        files: dict[str, bytes] = {}
        for path, _, size in signature:
            if size > self.max_file_bytes:
                files[path] = b"\0"  # recorded as skipped without reading it
                continue
            try:
                files[path] = (self.root / path).read_bytes()
            except OSError:
                continue
        self._index = _build_index(files, self.max_files, self.max_file_bytes, len(sources))
        self._signature = key
        return self._index

    def findings(self) -> list[Finding]:
        """Lint and cleanup findings of the working tree, computed on first use."""
        index = self.index()
        if index.findings is None:
            index.findings = scan(index.result, index.sources, self._scan_cache)
        return index.findings

    def base_findings(self, base_sha: str) -> list[Finding]:
        """Findings of the committed tree at `base_sha`, cached with its analysis."""
        base = self.base_index(base_sha)
        if base.findings is None:
            # A copy: files the edit left alone are not scanned twice, and the working tree's
            # own cache keeps its entries.
            base.findings = scan(base.result, base.sources, dict(self._scan_cache))
        return base.findings

    def base_index(self, base_sha: str) -> Index:
        """Analysis of the committed tree at `base_sha` (cached per SHA)."""
        if base_sha in self._base_cache:
            return self._base_cache[base_sha]
        out = self._git("ls-tree", "-r", "-z", "--name-only", base_sha)
        sources: list[str] = []
        configs: list[str] = []
        for path in out.decode("utf-8", "replace").split("\0"):
            if not path or "\n" in path:
                continue
            cfg, src = _wanted(path)
            if cfg:
                configs.append(path)
            elif src:
                sources.append(path)
        wanted = sources[: self.max_files] + configs
        files = self._cat_files(base_sha, wanted)
        built = _build_index(files, self.max_files, self.max_file_bytes, len(sources))
        self._base_cache = {base_sha: built}  # keep one base; agents rarely switch
        return built

    def _cat_files(self, sha: str, paths: list[str]) -> dict[str, bytes]:
        if not paths:
            return {}
        request = "".join(f"{sha}:./{p}\n" for p in paths).encode()
        data = self._git("cat-file", "--batch", stdin=request)
        files: dict[str, bytes] = {}
        pos = 0
        for path in paths:
            eol = data.find(b"\n", pos)
            if eol < 0:
                raise WorkspaceError("git cat-file returned truncated output")
            header = data[pos:eol].split()
            pos = eol + 1
            if len(header) < 3 or header[1] != b"blob":
                continue  # "missing" or not a blob
            size = int(header[2])
            files[path] = data[pos : pos + size]
            pos += size + 1
        return files
