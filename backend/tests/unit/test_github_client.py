import httpx
import pytest

from app.core.errors import AppError, ErrorCode
from app.services.github_service import GitHubClient


async def test_rejected_token_falls_back_to_anonymous() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        seen.append(auth)
        if auth:
            return httpx.Response(401, json={"message": "Bad credentials"})
        return httpx.Response(
            200,
            json={"resources": {"core": {"limit": 60, "remaining": 59, "reset": 1_900_000_000}}},
            headers={"x-ratelimit-remaining": "59", "x-ratelimit-limit": "60"},
        )

    gh = GitHubClient("expired-token", transport=httpx.MockTransport(handler))
    first = await gh.get_rate_limit()
    assert first.limit == 60 and first.authenticated is False
    # Later calls go straight out without the bad token.
    await gh.get_rate_limit()
    assert seen == ["Bearer expired-token", None, None]
    await gh.aclose()


async def test_anonymous_401_is_not_retried() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, json={"message": "Requires authentication"})

    gh = GitHubClient(None, transport=httpx.MockTransport(handler))
    with pytest.raises(AppError) as err:
        await gh.get_rate_limit()
    assert err.value.code == ErrorCode.GITHUB_UNAVAILABLE
    assert calls == 1
    await gh.aclose()
