"""Declarative read-only REST skills (SPEC §28)."""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx
import pytest

from agent.errors import ConfigError
from agent.net.fetch import SafeFetcher
from agent.security.capabilities import CapabilityGrant
from agent.security.credentials import EnvCredentialStore
from agent.security.ssrf import ValidatedURL
from agent.skills.base import SkillContext
from agent.skills.rest import RestSkill, load_rest_definitions

_DEFINITION = {
    "name": "Front conversations",
    "description": "List conversations",
    "method": "GET",
    "url": "https://api2.frontapp.com/conversations",
    "network": ["api2.frontapp.com:443"],
    "credential": ["front-api-key"],
    "query": {"limit": "${param:limit}"},
    "headers": {"Authorization": "Bearer ${credential:front-api-key}"},
    "parameters": {
        "limit": {"type": "integer", "required": False, "default": 10},
    },
    "response_format": "json",
    "extract": "results",
}


@pytest.fixture(autouse=True)
def _offline_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_validate(url: str, **_: object) -> ValidatedURL:
        parts = urlsplit(url)
        return ValidatedURL(
            url=url,
            scheme=parts.scheme,
            host=parts.hostname or "",
            port=parts.port or 443,
            addresses=("140.82.112.3",),
        )

    monkeypatch.setattr("agent.net.fetch.validate_public_url", fake_validate)


def _definition(**overrides: object) -> dict[str, object]:
    data = dict(_DEFINITION)
    data.update(overrides)
    return data


def _context(
    *, grants: list[CapabilityGrant] | None = None, token: str | None = "tok"
) -> SkillContext:
    return SkillContext(
        jid="alice@example.com",
        grants=grants
        if grants is not None
        else [
            CapabilityGrant.parse("network", ["api2.frontapp.com:443"]),
            CapabilityGrant.parse("credential", ["front-api-key"]),
        ],
        credential_store=EnvCredentialStore(overrides={"front-api-key": token} if token else {}),
    )


def _fetcher(handler: httpx.MockTransport) -> SafeFetcher:
    return SafeFetcher(client=httpx.AsyncClient(transport=handler))


def _skill(handler: httpx.MockTransport, definition: dict[str, object] | None = None) -> RestSkill:
    loaded = load_rest_definitions({"front": definition or _definition()})
    return RestSkill(loaded[0], _fetcher(handler))


async def test_rest_skill_renders_query_header_and_extracts_json() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"results": [{"id": "cnv_1"}]},
            headers={"content-type": "application/json"},
        )

    skill = _skill(httpx.MockTransport(handler))
    result = await skill.execute({"limit": 5}, _context())

    assert result.ok
    request = requests[0]
    assert str(request.url) == "https://api2.frontapp.com/conversations?limit=5"
    assert request.headers["authorization"] == "Bearer tok"
    assert "UNTRUSTED_EXTERNAL_CONTENT" in result.content
    assert "cnv_1" in result.content
    assert result.data["action"] == "front"


async def test_rest_skill_rejects_missing_required_parameter() -> None:
    definition = _definition(
        parameters={"q": {"type": "string", "required": True}},
        query={"q": "${param:q}"},
    )
    skill = _skill(httpx.MockTransport(lambda r: httpx.Response(200, json={})), definition)
    result = await skill.execute({}, _context())
    assert not result.ok
    assert "missing" in (result.error or "").lower()


async def test_rest_skill_requires_credential_before_calling() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        requests.append(request)
        return httpx.Response(200, json={})

    skill = _skill(httpx.MockTransport(handler))
    result = await skill.execute({"limit": 1}, _context(token=None))
    assert not result.ok
    assert requests == []


async def test_rest_skill_checks_network_grant() -> None:
    skill = _skill(httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    result = await skill.execute(
        {"limit": 1},
        _context(grants=[CapabilityGrant.parse("credential", ["front-api-key"])]),
    )
    assert not result.ok
    assert "not permitted" in (result.error or "").lower()


async def test_rest_skill_blocks_header_injection_from_parameter() -> None:
    definition = _definition(
        parameters={"q": {"type": "string", "required": True}},
        query={"q": "${param:q}"},
        headers={
            "Authorization": "Bearer ${credential:front-api-key}",
            "X-Query": "${param:q}",
        },
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        requests.append(request)
        return httpx.Response(200, json={})

    skill = _skill(httpx.MockTransport(handler), definition)
    result = await skill.execute({"q": "ok\r\nInjected: yes"}, _context())
    assert not result.ok
    assert requests == []


def test_rest_definition_rejects_write_methods_and_bad_urls() -> None:
    for override in (
        {"method": "POST"},
        {"url": "https://other.example/conversations"},
        {"url": "https://api2.frontapp.com/${param:path}"},
        {"network": []},
    ):
        with pytest.raises(ConfigError):
            load_rest_definitions({"front": _definition(**override)})


def test_rest_definition_rejects_undeclared_placeholders() -> None:
    with pytest.raises(ConfigError):
        load_rest_definitions({"front": _definition(query={"q": "${param:missing}"})})
    with pytest.raises(ConfigError):
        load_rest_definitions(
            {"front": _definition(headers={"Authorization": "${credential:other}"})}
        )


def test_rest_definition_requires_optional_params_to_have_defaults() -> None:
    with pytest.raises(ConfigError):
        load_rest_definitions(
            {
                "front": _definition(
                    parameters={"limit": {"type": "integer"}},
                    query={"limit": "${param:limit}"},
                )
            }
        )
