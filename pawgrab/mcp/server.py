from __future__ import annotations

from pawgrab.mcp import client

_TOOLS = (
    client.scrape,
    client.parse,
    client.agent,
    client.index_search,
    client.search,
    client.map_site,
    client.crawl,
    client.crawl_status,
)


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


def build_server():
    """Build an MCP server with all Pawgrab tools."""
    server = _server_class()("pawgrab")

    for tool in _TOOLS:
        server.tool()(tool)
    return server
