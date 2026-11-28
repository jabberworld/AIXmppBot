"""Connect configured MCP servers and expose allowed tools as skills."""

from __future__ import annotations

import logging
from collections.abc import Callable

from agent.config.models import McpConfig, McpServerConfig
from agent.mcp.client import McpClient, StdioMcpClient
from agent.skills.mcp import McpSkill

log = logging.getLogger(__name__)

ClientFactory = Callable[[McpServerConfig], McpClient]


class McpBridge:
    def __init__(
        self,
        config: McpConfig,
        *,
        client_factory: ClientFactory | None = None,
    ) -> None:
        self.config = config
        self._client_factory = client_factory or (lambda server: StdioMcpClient(server))
        self._clients: list[McpClient] = []

    async def start(self) -> list[McpSkill]:
        skills: list[McpSkill] = []
        used: set[str] = set()
        for server in self.config.servers:
            client = self._client_factory(server)
            try:
                await client.connect()
                tools = await client.list_tools()
            except Exception:  # noqa: BLE001 - one broken server must not kill the agent
                log.exception("MCP server %s failed to start", server.id)
                try:
                    await client.aclose()
                except Exception:  # noqa: BLE001
                    pass
                continue
            self._clients.append(client)
            allowed = set(server.allowed_tools)
            for tool in tools:
                if tool.name not in allowed:
                    continue
                skill = McpSkill(
                    server.id,
                    tool,
                    client,
                    max_output_chars=server.max_output_chars,
                )
                name = skill.skill_name
                if name in used:
                    suffix = 2
                    while f"{name}_{suffix}" in used:
                        suffix += 1
                    skill.skill_name = f"{name}_{suffix}"[:64]
                used.add(skill.skill_name)
                skills.append(skill)
        return skills

    async def aclose(self) -> None:
        for client in self._clients:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                log.exception("Failed to close MCP client")
        self._clients.clear()
