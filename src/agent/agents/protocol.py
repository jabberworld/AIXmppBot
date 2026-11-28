"""Agent-to-agent protocol scaffolding.

Only the namespace and data shapes are implemented. Remote discovery/execute is
deliberately staged: federation must not be claimed until authorization and
transport handlers exist.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

AGENT_NAMESPACE = "urn:fluux:agent:0"


@dataclass(frozen=True)
class AgentCapabilities:
    name: str
    description: str = ""
    skills: tuple[str, ...] = ()
    personas: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "description": self.description,
            "skills": list(self.skills),
            "personas": list(self.personas),
        }


@dataclass(frozen=True)
class DiscoverRequest:
    requester_jid: str


@dataclass(frozen=True)
class ExecuteRequest:
    requester_jid: str
    task: str
    context: str = ""
    capabilities: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ConfirmRequest:
    requester_jid: str
    action_id: str
    approved: bool


class AgentProtocol(Protocol):
    """Future remote-agent interface; not wired to XMPP yet."""

    async def discover(self, request: DiscoverRequest) -> AgentCapabilities: ...

    async def execute(self, request: ExecuteRequest) -> str: ...

    async def confirm(self, request: ConfirmRequest) -> bool: ...
