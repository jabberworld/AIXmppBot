"""Skill adapter for one MCP tool (SPEC §34)."""

from __future__ import annotations

import re
from typing import Any

from agent.errors import AgentError
from agent.mcp.client import McpClient, McpToolInfo
from agent.security.injection import wrap_untrusted
from agent.skills.base import BaseSkill, SkillContext, SkillResult

_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")


class McpSkill(BaseSkill):
    def __init__(
        self,
        server_id: str,
        tool: McpToolInfo,
        client: McpClient,
        *,
        max_output_chars: int = 12000,
    ) -> None:
        self.server_id = server_id
        self.tool = tool
        self.client = client
        self.max_output_chars = max(500, max_output_chars)
        self.skill_name = _UNSAFE.sub("_", f"mcp_{server_id}_{tool.name}")[:64]
        self.skill_description = (
            f"MCP tool '{tool.name}' from server '{server_id}'. {tool.description}".strip()
        )
        schema = tool.input_schema or {"type": "object", "properties": {}}
        if not isinstance(schema, dict) or schema.get("type") != "object":
            schema = {"type": "object", "properties": {}}
        self.schema = schema

    async def execute(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        try:
            result = await self.client.call_tool(self.tool.name, arguments)
        except AgentError as exc:
            return SkillResult.failure(f"MCP call failed: {exc}")
        except Exception as exc:  # noqa: BLE001 - server failures are tool failures
            return SkillResult.failure(f"MCP call failed: {exc}")
        if result.is_error:
            return SkillResult.failure(result.content or "MCP tool returned an error")
        content = result.content[: self.max_output_chars]
        if len(result.content) > self.max_output_chars:
            content += "\n… [truncated]"
        fenced = wrap_untrusted(
            content or "(no output)",
            source=f"mcp:{self.server_id}:{self.tool.name}",
        )
        return SkillResult.success(fenced, server=self.server_id, tool=self.tool.name)
