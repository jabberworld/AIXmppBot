"""MCP client abstraction and stdio implementation.

The concrete client lazily imports the optional ``mcp`` package so the base
runtime has no hard dependency on it.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any, Protocol

from agent.config.models import McpServerConfig
from agent.errors import ConfigError


@dataclass(frozen=True)
class McpToolInfo:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class McpToolResult:
    content: str
    is_error: bool = False


class McpClient(Protocol):
    async def connect(self) -> None: ...

    async def list_tools(self) -> list[McpToolInfo]: ...

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> McpToolResult: ...

    async def aclose(self) -> None: ...


class StdioMcpClient:
    def __init__(self, config: McpServerConfig) -> None:
        self.config = config
        self._stack: AsyncExitStack | None = None
        self._session: Any = None

    async def connect(self) -> None:
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except ImportError as exc:  # pragma: no cover - optional extra
            raise ConfigError(
                "MCP support requires the 'mcp' extra (pip install -e '.[mcp]')"
            ) from exc

        stack = AsyncExitStack()
        try:
            params = StdioServerParameters(
                command=self.config.command,
                args=self.config.args,
                env={**os.environ, **self.config.env},
            )
            read, write = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
        except Exception:
            await stack.aclose()
            raise
        self._stack = stack
        self._session = session

    async def list_tools(self) -> list[McpToolInfo]:
        if self._session is None:
            raise RuntimeError("MCP client is not connected")
        result = await asyncio.wait_for(
            self._session.list_tools(), timeout=self.config.timeout_seconds
        )
        tools: list[McpToolInfo] = []
        for tool in getattr(result, "tools", []) or []:
            schema = getattr(tool, "inputSchema", None) or {}
            if not isinstance(schema, dict):
                schema = {}
            tools.append(
                McpToolInfo(
                    name=str(getattr(tool, "name", "")),
                    description=str(getattr(tool, "description", "") or ""),
                    input_schema=schema,
                )
            )
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> McpToolResult:
        if self._session is None:
            raise RuntimeError("MCP client is not connected")
        result = await asyncio.wait_for(
            self._session.call_tool(name, arguments), timeout=self.config.timeout_seconds
        )
        parts: list[str] = []
        for block in getattr(result, "content", []) or []:
            text = getattr(block, "text", None)
            if text is not None:
                parts.append(str(text))
            elif getattr(block, "type", None) == "image":
                parts.append("[image result omitted]")
        return McpToolResult(
            content="\n".join(parts).strip(),
            is_error=bool(getattr(result, "isError", False)),
        )

    async def aclose(self) -> None:
        if self._stack is not None:
            await self._stack.aclose()
            self._stack = None
            self._session = None
