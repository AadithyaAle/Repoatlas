"""Token guardrails: every tool answer is one page that fits a hard token budget.

Queries return plain dicts whose lists are wrapped in `Page` (the full, ordered list). `render`
cuts every page to the same `[offset, offset + limit)` window and, when the JSON is still over
budget, shrinks that window. All lists therefore share one offset, so following
`more_available` never skips or repeats an item.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

Json = dict[str, Any]

DEFAULT_MAX_TOKENS = 1500
MIN_MAX_TOKENS = 300
MAX_MAX_TOKENS = 4000

# Hard ceilings per tool: raising --max-tokens never takes an answer above these.
TOOL_CAPS: dict[str, int] = {
    "repo_overview": 4000,
    "get_file_context": 3000,
    "blast_radius": 4000,
    "find_tests_for": 2000,
    "find_symbol": 2000,
    "check_change": 4000,
    "codebase_map": 500,
    "get_findings": 3000,
    "suggest_cleanup_tasks": 3000,
    "propose_rule": 500,
    "debug_error": 3000,
}

# Tokenizers differ, so tokens are estimated from bytes. Code paths and JSON average more than
# three bytes per token, which makes this an over-estimate for typical answers.
BYTES_PER_TOKEN = 3
_MAX_STRING = 300
_SHORT_STRING = 80  # last resort when a single item per list is still over budget


@dataclass(slots=True, frozen=True)
class Page:
    """A full list that `view` cuts to the requested window.

    cap: show at most this many, on the first page only (examples, not a list to page through)
    announce: report `<key>_more`; off for rankings, where the tail is noise
    fmt: turns the visible window into its JSON shape
    """

    items: list[Any]
    cap: int | None = None
    announce: bool = True
    fmt: Callable[[list[Any]], Any] | None = None


def estimate_tokens(text: str) -> int:
    return -(-len(text.encode("utf-8", "replace")) // BYTES_PER_TOKEN)


def clip(text: str, size: int = _MAX_STRING) -> str:
    return text if len(text) <= size else text[: size - 1] + "…"


def _clip_all(value: Any, size: int) -> Any:
    if isinstance(value, str):
        return clip(value, size)
    if isinstance(value, dict):
        return {_clip_all(k, size): _clip_all(v, size) for k, v in value.items()}
    if isinstance(value, list):
        return [_clip_all(v, size) for v in value]
    return value


def _window(data: Json, limit: int, offset: int) -> tuple[Json, bool]:
    out: Json = {}
    pageable = False
    for key, value in data.items():
        if isinstance(value, dict):
            out[key], nested = _window(value, limit, offset)
            pageable = pageable or nested
            continue
        if not isinstance(value, Page):
            out[key] = value
            continue
        if value.cap is None:
            shown = value.items[offset : offset + limit]
            hidden = max(0, len(value.items) - offset - limit)
        else:
            shown = [] if offset else value.items[: min(limit, value.cap)]
            hidden = 0 if offset else len(value.items) - len(shown)
        if offset and not shown:
            continue  # exhausted on an earlier page
        out[key] = value.fmt(shown) if value.fmt else shown
        if hidden and value.announce:
            out[f"{key}_more"] = hidden
            pageable = pageable or value.cap is None
    return out, pageable


def view(data: Json, limit: int, offset: int = 0) -> Json:
    """One page of `data`, with a `more_available` hint when a list continues."""
    out, pageable = _window(data, limit, offset)
    if pageable:
        out["more_available"] = f"call again with offset={offset + limit}"
    return out


def _dump(data: Json) -> str:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


def render(data: Json, *, max_tokens: int, limit: int = 1, offset: int = 0) -> str:
    """Compact JSON for one page, never above `max_tokens` (as measured by `estimate_tokens`)."""

    def attempt(size: int, string_size: int = _MAX_STRING) -> str | None:
        page = view(data, size, offset)
        if size < limit:
            note = f"shortened to fit {max_tokens} tokens"
            more = page.get("more_available")
            page["more_available"] = f"{more} ({note})" if more else note
        text = _dump(_clip_all(page, string_size))
        return text if estimate_tokens(text) <= max_tokens else None

    if (text := attempt(limit)) is not None:
        return text
    best: str | None = None
    low, high = 1, limit - 1
    while low <= high:
        mid = (low + high) // 2
        if (text := attempt(mid)) is not None:
            best, low = text, mid + 1
        else:
            high = mid - 1
    return (
        best
        or attempt(1, _SHORT_STRING)
        or _dump({"error": f"answer does not fit {max_tokens} tokens; ask about fewer paths"})
    )
