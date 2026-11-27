"""Read-only GitHub skill (SPEC §27)."""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx
import pytest

from agent.net.fetch import SafeFetcher
from agent.security.capabilities import CapabilityGrant
from agent.security.credentials import EnvCredentialStore
from agent.security.ssrf import ValidatedURL
from agent.skills.base import SkillContext
from agent.skills.github import GitHubSkill

API = "https://api.github.com"
_GRANTS = [
    CapabilityGrant.parse("network", ["api.github.com:443"]),
    CapabilityGrant.parse("credential", ["github-token"]),
]


def _fake_validate(url: str, **_: object) -> ValidatedURL:
    parts = urlsplit(url)
    return ValidatedURL(
        url=url,
        scheme=parts.scheme,
        host=parts.hostname or "",
        port=parts.port or 443,
        addresses=("140.82.112.3",),
    )


@pytest.fixture(autouse=True)
def _offline_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent.net.fetch.validate_public_url", _fake_validate)


def _context(
    *, grants: list[CapabilityGrant] | None = None, token: str | None = "tok"
) -> SkillContext:
    return SkillContext(
        jid="alice@example.com",
        grants=grants if grants is not None else list(_GRANTS),
        credential_store=EnvCredentialStore(overrides={"github-token": token} if token else {}),
    )


def _fetcher(handler: httpx.MockTransport) -> SafeFetcher:
    return SafeFetcher(client=httpx.AsyncClient(transport=handler))


async def test_get_repository_is_read_only_and_authenticated() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"full_name": "octo/repo"},
            headers={"content-type": "application/json"},
        )

    skill = GitHubSkill(_fetcher(httpx.MockTransport(handler)))
    result = await skill.execute(
        {"action": "get_repository", "owner": "octo", "repo": "repo"},
        _context(),
    )

    assert result.ok
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "GET"
    assert str(request.url) == f"{API}/repos/octo/repo"
    assert request.headers["authorization"] == "Bearer tok"
    assert request.headers["x-github-api-version"] == "2022-11-28"
    assert "UNTRUSTED_EXTERNAL_CONTENT" in result.content
    assert "octo/repo" in result.content


async def test_missing_credential_does_not_call_github() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        requests.append(request)
        return httpx.Response(200, json={})

    skill = GitHubSkill(_fetcher(httpx.MockTransport(handler)))
    result = await skill.execute(
        {"action": "get_repository", "owner": "octo", "repo": "repo"},
        _context(token=None),
    )
    assert not result.ok
    assert requests == []


async def test_network_grant_is_checked() -> None:
    skill = GitHubSkill(_fetcher(httpx.MockTransport(lambda r: httpx.Response(200))))
    result = await skill.execute(
        {"action": "get_repository", "owner": "octo", "repo": "repo"},
        _context(grants=[CapabilityGrant.parse("credential", ["github-token"])]),
    )
    assert not result.ok
    assert "not permitted" in (result.error or "").lower()


async def test_write_actions_are_not_exposed() -> None:
    skill = GitHubSkill(_fetcher(httpx.MockTransport(lambda r: httpx.Response(200))))
    result = await skill.execute({"action": "delete_repository"}, _context())
    assert not result.ok
    assert "unsupported" in (result.error or "").lower()


async def test_invalid_repository_segment_is_rejected() -> None:
    skill = GitHubSkill(_fetcher(httpx.MockTransport(lambda r: httpx.Response(200))))
    result = await skill.execute(
        {"action": "get_repository", "owner": "../../evil", "repo": "repo"},
        _context(),
    )
    assert not result.ok
    assert "invalid" in (result.error or "").lower()


async def test_not_found_and_rate_limit_errors() -> None:
    skill = GitHubSkill(
        _fetcher(httpx.MockTransport(lambda r: httpx.Response(404, json={"message": "Not Found"})))
    )
    missing = await skill.execute(
        {"action": "get_issue", "owner": "octo", "repo": "repo", "number": 1},
        _context(),
    )
    assert not missing.ok
    assert "404" in (missing.error or "")

    limited = GitHubSkill(
        _fetcher(
            httpx.MockTransport(
                lambda r: httpx.Response(
                    403,
                    json={"message": "rate limited"},
                    headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "123"},
                )
            )
        )
    )
    result = await limited.execute(
        {"action": "list_issues", "owner": "octo", "repo": "repo"},
        _context(),
    )
    assert not result.ok
    assert "rate limit" in (result.error or "").lower()


async def test_default_owner_and_search() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"items": []}, headers={"content-type": "application/json"})

    skill = GitHubSkill(_fetcher(httpx.MockTransport(handler)), default_owner="octo")
    result = await skill.execute(
        {"action": "list_commits", "repo": "repo"},
        _context(),
    )
    assert result.ok
    assert str(requests[0].url).startswith(f"{API}/repos/octo/repo/commits")


async def test_redirect_does_not_forward_authorization() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "api.github.com":
            return httpx.Response(302, headers={"location": "https://evil.example/final"})
        return httpx.Response(200, text="ok")

    fetcher = _fetcher(httpx.MockTransport(handler))
    await fetcher.fetch(
        f"{API}/start",
        headers={"Authorization": "Bearer tok"},
    )

    assert len(requests) == 2
    assert requests[0].headers["authorization"] == "Bearer tok"
    assert "authorization" not in requests[1].headers
