"""Pure path filters shared by every ingestion path (GitHub tarball, local working tree)."""

import posixpath
import re

from app.engine.ast_parser import SUPPORTED_EXTENSIONS

SKIP_DIRS = frozenset(
    {
        "node_modules",
        ".git",
        "dist",
        "build",
        ".next",
        "out",
        "coverage",
        "__pycache__",
        ".venv",
        "venv",
        "vendor",
        "site-packages",
        ".tox",
        ".mypy_cache",
    }
)
_SKIP_SUFFIXES = (".min.js", ".min.mjs", ".min.cjs", ".d.ts", ".d.mts", ".d.cts")


def in_skipped_dir(path: str) -> bool:
    """True when any directory component of the repo-relative `path` is in `SKIP_DIRS`."""
    return any(part in SKIP_DIRS for part in path.split("/")[:-1])


def is_config(path: str) -> bool:
    """tsconfig*.json / jsconfig.json (alias resolution) and package.json (monorepo workspace
    packages, so `@scope/pkg` imports resolve to the package's sources)."""
    base = posixpath.basename(path)
    return base in {"jsconfig.json", "package.json"} or (
        base.startswith("tsconfig") and base.endswith(".json")
    )


_TEST_DIR_RE = re.compile(r"(^|/)(tests?|__tests__|__mocks__|spec|specs|e2e|testing)/", re.I)
_TEST_FILE_RE = re.compile(
    r"(^|/)(test_[^/]*\.py|[^/]*_test\.py|conftest\.py|[^/]*\.(test|spec)\.[cm]?[jt]sx?"
    r"|[^/]*_(unit)?tests?\.(c|cc|cpp|cxx)|tests?_[^/]*\.(c|cc|cpp|cxx))$",
    re.I,
)


def is_test_path(path: str) -> bool:
    """Heuristic: a test / fixture file (mirrors the frontend's `isTestPath`)."""
    return bool(_TEST_DIR_RE.search(path) or _TEST_FILE_RE.search(path))


def is_source(path: str) -> bool:
    """A parseable source file (minified bundles and declaration files excluded)."""
    if path.lower().endswith(_SKIP_SUFFIXES):
        return False
    return posixpath.splitext(path)[1] in SUPPORTED_EXTENSIONS
