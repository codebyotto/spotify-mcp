"""Smoke test: the server is reachable through the MCP protocol (in-memory)."""

from fastmcp import Client

from spotify_mcp.server import mcp


async def test_server_initializes_and_lists_tools():
    async with Client(mcp) as client:
        # A successful tools/list round-trip proves the MCP handshake works.
        tools = await client.list_tools()
        assert isinstance(tools, list)
