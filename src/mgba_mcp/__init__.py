"""mGBA MCP Server - Programmatic Game Boy/GBC emulator control."""

__version__ = "0.1.0"

from mgba_mcp.client import MCPClient, ToolResult  # noqa: F401

__all__ = ["MCPClient", "ToolResult", "__version__"]
