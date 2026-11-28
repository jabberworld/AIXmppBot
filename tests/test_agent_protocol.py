"""Agent discovery/protocol scaffolding (SPEC §44/§45)."""

from __future__ import annotations

from agent.agents.protocol import (
    AGENT_NAMESPACE,
    AgentCapabilities,
    ConfirmRequest,
    DiscoverRequest,
    ExecuteRequest,
)


def test_namespace_and_capabilities_serialization() -> None:
    assert AGENT_NAMESPACE == "urn:fluux:agent:0"
    caps = AgentCapabilities(
        name="researcher",
        description="Research agent",
        skills=("web_search",),
        personas=("researcher",),
    )
    assert caps.to_dict() == {
        "name": "researcher",
        "description": "Research agent",
        "skills": ["web_search"],
        "personas": ["researcher"],
    }


def test_protocol_request_shapes() -> None:
    assert DiscoverRequest(requester_jid="alice@example.com").requester_jid.endswith("@example.com")
    execute = ExecuteRequest(requester_jid="alice@example.com", task="summarise")
    assert execute.context == ""
    assert ConfirmRequest(requester_jid="alice@example.com", action_id="a", approved=True).approved
