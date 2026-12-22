"""Command line for the RepoAtlas MCP server.

    python -m app.mcp_server --root /path/to/repo                    # serve MCP over stdio
    python -m app.mcp_server --root /path/to/repo --allow-map-write  # agents may write the map
    python -m app.mcp_server --root /path/to/repo --write-map        # write the map, then exit

`--write-map` does not need the `mcp` extra, so it is the fallback when the MCP SDK or an MCP
client is unavailable (CI, git hooks, plain shells).
"""

import argparse
import json
import os
import sys

from app.mcp_server.budget import DEFAULT_MAX_TOKENS, MAX_MAX_TOKENS, MIN_MAX_TOKENS
from app.mcp_server.workspace import Workspace, WorkspaceError


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _token_budget(value: str) -> int:
    number = int(value)
    if not MIN_MAX_TOKENS <= number <= MAX_MAX_TOKENS:
        raise argparse.ArgumentTypeError(f"must be from {MIN_MAX_TOKENS} to {MAX_MAX_TOKENS}")
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="repoatlas-mcp", description=__doc__.split("\n")[0])
    parser.add_argument(
        "--root",
        default=os.environ.get("REPOATLAS_ROOT", os.getcwd()),
        help="repository to index (default: $REPOATLAS_ROOT or the current directory)",
    )
    parser.add_argument("--max-files", type=_positive, default=None)
    parser.add_argument(
        "--max-tokens",
        type=_token_budget,
        default=os.environ.get("REPOATLAS_MAX_TOKENS") or DEFAULT_MAX_TOKENS,
        help="token budget per tool answer, estimated from its size "
        f"({MIN_MAX_TOKENS}-{MAX_MAX_TOKENS}, default: $REPOATLAS_MAX_TOKENS or "
        f"{DEFAULT_MAX_TOKENS})",
    )
    parser.add_argument(
        "--allow-map-write",
        action="store_true",
        default=os.environ.get("REPOATLAS_ALLOW_MAP_WRITE") == "1",
        help="let the codebase_map tool write .repoatlas/MAP.md (the only file it can write)",
    )
    parser.add_argument(
        "--write-map",
        action="store_true",
        help="write or refresh .repoatlas/MAP.md and exit (no MCP SDK needed)",
    )
    parser.add_argument("--force", action="store_true", help="with --write-map: rewrite if fresh")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    kwargs = {"max_files": args.max_files} if args.max_files else {}
    try:
        ws = Workspace(args.root, **kwargs)
    except WorkspaceError as exc:
        sys.exit(f"repoatlas: {exc}")

    if args.write_map:
        from app.mcp_server import agent_map

        try:
            result = agent_map.write(ws, ws.index(), ws.head(), force=args.force)
        except (WorkspaceError, OSError) as exc:
            sys.exit(f"repoatlas: {exc}")
        print(json.dumps(result))
        return

    try:
        from app.mcp_server.server import build_server
    except ImportError as exc:  # the optional `mcp` extra is not installed
        sys.exit(
            "repoatlas: the MCP SDK is not installed "
            f"({exc.name or exc}). Run with `uv run --extra mcp ...` or "
            "`pip install 'mcp>=2.3,<3'`. To still give agents a codebase overview without MCP, "
            "run with --write-map and point them at .repoatlas/MAP.md."
        )
    build_server(ws, allow_map_write=args.allow_map_write, max_tokens=args.max_tokens).run("stdio")
