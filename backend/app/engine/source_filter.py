"""Pure path filters shared by every ingestion path (GitHub tarball, local working tree)."""

import posixpath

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
    """tsconfig*.json / jsconfig.json, used for alias resolution."""
    base = posixpath.basename(path)
    return base == "jsconfig.json" or (base.startswith("tsconfig") and base.endswith(".json"))


def is_source(path: str) -> bool:
    """A parseable source file (minified bundles and declaration files excluded)."""
    if path.lower().endswith(_SKIP_SUFFIXES):
        return False
    return posixpath.splitext(path)[1] in SUPPORTED_EXTENSIONS
