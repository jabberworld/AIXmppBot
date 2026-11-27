"""Web search providers and the ``web_search`` skill (SPEC §20)."""

from __future__ import annotations

import httpx
import pytest

from agent.errors import SkillError
from agent.search.base import SearchResponse, SearchResult
from agent.search.tavily import TavilyProvider
from agent.security.capabilities import CapabilityGrant
from agent.security.credentials import EnvCredentialStore
from agent.skills.base import SkillContext
from agent.skills.web_search import WebSearchSkill


class StubProvider:
    endpoint = "https://api.test/search"
    credential_name = "stub-api-key"

    def __init__(self, response: SearchResponse) -> None:
        self.response = response
        self.queries: list[tuple[str, int]] = []
        self.api_keys: list[str | None] = []

    async def search(
        self,
        query: str,
        *,
        max_results: int = 5,
        api_key: str | None = None,
    ) -> SearchResponse:
        self.queries.append((query, max_results))
        self.api_keys.append(api_key)
        return self.response

    async def aclose(self) -> None:
        pass


def _context(
    *,
    grants: list[CapabilityGrant] | None = None,
    credential_store: EnvCredentialStore | None = None,
) -> SkillContext:
    return SkillContext(
        jid="alice@example.com",
        grants=grants
        if grants is not None
        else [
            CapabilityGrant.parse("network", ["api.test:443"]),
            CapabilityGrant.parse("credential", ["stub-api-key"]),
        ],
        credential_store=credential_store
        or EnvCredentialStore(overrides={"stub-api-key": "test-key"}),
    )


async def test_search_skill_returns_fenced_results() -> None:
    provider = StubProvider(
        SearchResponse(
            query="xmpp",
            results=[
                SearchResult(title="XMPP", url="https://xmpp.org", snippet="Protocol"),
            ],
        )
    )
    skill = WebSearchSkill(provider)  # type: ignore[arg-type]
    result = await skill.execute({"query": "xmpp"}, _context())

    assert result.ok
    assert "xmpp.org" in result.content
    assert "UNTRUSTED_EXTERNAL_CONTENT" in result.content
    assert result.data["result_count"] == 1
    assert provider.api_keys == ["test-key"]


async def test_search_skill_denies_ungranted_host() -> None:
    provider = StubProvider(SearchResponse(query="q"))
    skill = WebSearchSkill(provider)  # type: ignore[arg-type]
    context = _context(grants=[CapabilityGrant.parse("credential", ["stub-api-key"])])
    result = await skill.execute({"query": "q"}, context)
    assert not result.ok
    assert "not permitted" in (result.error or "").lower()


async def test_search_skill_requires_credential() -> None:
    provider = StubProvider(SearchResponse(query="q"))
    skill = WebSearchSkill(provider)  # type: ignore[arg-type]
    context = _context(
        grants=[CapabilityGrant.parse("network", ["api.test:443"])],
        credential_store=EnvCredentialStore(),
    )
    result = await skill.execute({"query": "q"}, context)
    assert not result.ok
    assert "failed" in (result.error or "").lower()


async def test_search_skill_rejects_empty_query() -> None:
    provider = StubProvider(SearchResponse(query=""))
    skill = WebSearchSkill(provider)  # type: ignore[arg-type]
    result = await skill.execute({"query": "   "}, _context())
    assert not result.ok


async def test_search_skill_clamps_max_results() -> None:
    provider = StubProvider(SearchResponse(query="q"))
    skill = WebSearchSkill(provider)  # type: ignore[arg-type]
    await skill.execute({"query": "q", "max_results": 999}, _context())
    assert provider.queries[0][1] == 10


def test_tavily_requires_key() -> None:
    with pytest.raises(SkillError):
        TavilyProvider("")


async def test_tavily_parses_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "answer": "42",
                "results": [
                    {"title": "T", "url": "https://x.test", "content": "snip", "score": 0.9}
                ],
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = TavilyProvider("key", client=client)
    response = await provider.search("meaning of life", max_results=3)
    assert response.answer == "42"
    assert response.results[0].url == "https://x.test"
    assert response.results[0].score == 0.9


async def test_tavily_error_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = TavilyProvider("key", client=client)
    with pytest.raises(SkillError):
        await provider.search("q")
