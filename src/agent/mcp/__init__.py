"""Optional MCP bridge (SPEC §34)."""

from agent.mcp.bridge import McpBridge
from agent.mcp.client import McpClient, McpToolInfo, McpToolResult, StdioMcpClient

__all__ = [
    "McpBridge",
    "McpClient",
    "McpToolInfo",
    "McpToolResult",
    "StdioMcpClient",
]
