"""Agent-to-agent discovery/protocol scaffolding (SPEC §44/§45)."""

from agent.agents.protocol import (
    AGENT_NAMESPACE,
    AgentCapabilities,
    AgentProtocol,
    ConfirmRequest,
    DiscoverRequest,
    ExecuteRequest,
)

__all__ = [
    "AGENT_NAMESPACE",
    "AgentCapabilities",
    "AgentProtocol",
    "ConfirmRequest",
    "DiscoverRequest",
    "ExecuteRequest",
]
