"""Optional MCP bridge (SPEC §34)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent.config.models import McpConfig, McpServerConfig
from agent.errors import ConfigError
from agent.mcp.bridge import McpBridge
from agent.mcp.client import McpToolInfo, McpToolResult
from agent.skills.base import SkillContext


class FakeClient:
    def __init__(
        self,
        *,
        tools: list[McpToolInfo] | None = None,
        result: McpToolResult | None = None,
        fail_connect: bool = False,
    ) -> None:
        self.tools = tools or []
        self.result = result or McpToolResult(content="ok")
        self.fail_connect = fail_connect
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    async def connect(self) -> None:
        if self.fail_connect:
            raise RuntimeError("connect failed")

    async def list_tools(self) -> list[McpToolInfo]:
        return self.tools

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> McpToolResult:
        self.calls.append((name, arguments))
        return self.result

    async def aclose(self) -> None:
        self.closed = True


def _server(**overrides: object) -> McpServerConfig:
    data = {
        "id": "fs",
        "command": "fake",
        "allowed_tools": ["read_file"],
    }
    data.update(overrides)
    return McpServerConfig(**data)  # type: ignore[arg-type]


def _tool(name: str = "read_file") -> McpToolInfo:
    return McpToolInfo(
        name=name,
        description="Read a file",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
    )


async def test_bridge_registers_allowed_tools(tmp_path: Path) -> None:
    client = FakeClient(tools=[_tool(), _tool("delete_file")], result=McpToolResult("contents"))
    bridge = McpBridge(
        McpConfig(enabled=True, servers=[_server()]),
        client_factory=lambda server: client,
    )
    skills = await bridge.start()
    assert [skill.name for skill in skills] == ["mcp_fs_read_file"]

    result = await skills[0].execute(
        {"path": "/etc/hostname"}, SkillContext(jid="alice@example.com")
    )
    assert result.ok
    assert "contents" in result.content
    assert "UNTRUSTED_EXTERNAL_CONTENT" in result.content
    assert client.calls == [("read_file", {"path": "/etc/hostname"})]
    await bridge.aclose()
    assert client.closed


async def test_broken_server_is_skipped(tmp_path: Path) -> None:
    client = FakeClient(fail_connect=True)
    bridge = McpBridge(
        McpConfig(enabled=True, servers=[_server()]),
        client_factory=lambda server: client,
    )
    assert await bridge.start() == []
    await bridge.aclose()


async def test_mcp_error_result_is_failure(tmp_path: Path) -> None:
    client = FakeClient(
        tools=[_tool()],
        result=McpToolResult(content="permission denied", is_error=True),
    )
    bridge = McpBridge(
        McpConfig(enabled=True, servers=[_server()]),
        client_factory=lambda server: client,
    )
    skills = await bridge.start()
    result = await skills[0].execute({"path": "/root"}, SkillContext(jid="alice@example.com"))
    assert not result.ok
    assert "permission denied" in (result.error or "")


async def test_duplicate_tool_names_are_suffixed(tmp_path: Path) -> None:
    client = FakeClient(tools=[_tool("a.b"), _tool("a_b")])
    bridge = McpBridge(
        McpConfig(enabled=True, servers=[_server(allowed_tools=["a.b", "a_b"])]),
        client_factory=lambda server: client,
    )
    skills = await bridge.start()
    names = [skill.name for skill in skills]
    assert len(names) == len(set(names))


def test_mcp_config_validation(tmp_path: Path) -> None:
    from agent.config.loader import validate_config

    body = """
[xmpp]
mode = "c2s"
jid = "agent@example.com"
password = "secret"

[security]
allowed_domains = ["example.com"]

[llm]
provider = "openai"
model = "test"

[mcp]
enabled = true
"""
    path = tmp_path / "agent.toml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(ConfigError, match="servers"):
        validate_config(path)


def test_mcp_server_requires_allowed_tools(tmp_path: Path) -> None:
    from agent.config.loader import validate_config

    body = """
[xmpp]
mode = "c2s"
jid = "agent@example.com"
password = "secret"

[security]
allowed_domains = ["example.com"]

[llm]
provider = "openai"
model = "test"

[mcp]
enabled = true

[[mcp.servers]]
id = "fs"
command = "fake"
"""
    path = tmp_path / "agent.toml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(ConfigError, match="allowed_tools"):
        validate_config(path)
