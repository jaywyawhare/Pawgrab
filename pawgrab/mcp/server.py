from __future__ import annotations

from importlib import import_module

from pawgrab import mcp


def _server_class():
    """The server class of the installed MCP SDK, whichever version it is."""
    try:
        from mcp.server.mcpserver import MCPServer

        return MCPServer
    except ImportError:
        pass
    try:
        from mcp.server.fastmcp import FastMCP

        return FastMCP
    except ImportError as exc:  # pragma: no cover - import guard
        raise RuntimeError('MCP support requires the "mcp" extra: pip install "pawgrab[mcp]"') from exc


def image_class():
    """The image type of the installed MCP SDK, for tools that return a picture."""
    return import_module(_server_class().__module__.rpartition(".")[0]).Image


def build_server():
    """Build an MCP server with all Pawgrab tools."""
    server = _server_class()("pawgrab")
    for name in mcp.__all__:
        server.tool()(getattr(mcp, name))
    return server
