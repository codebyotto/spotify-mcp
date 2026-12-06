"""Listening-history tools invoked through MCP; Spotify HTTP mocked with respx."""

import pytest
from fastmcp.exceptions import ToolError

from spotify_mcp.client import API_BASE

TID = "4uLU6hMCjMI75M1A2tKUQC"


def _track(tid=TID, name="Song"):
    return {
        "id": tid,
        "uri": f"spotify:track:{tid}",
        "name": name,
        "artists": [{"name": "Artist"}],
        "album": {"name": "Album", "images": [{"url": "u"}]},
        "duration_ms": 180000,
        "explicit": True,
        "popularity": 70,
    }


async def test_history_tools_are_read_only_and_constrained(mcp_client):
    tools = {t.name: t.model_dump(by_alias=True, mode="json") for t in await mcp_client.list_tools()}
    for name in ("get_recently_played", "get_my_top_tracks"):
        ann = tools[name]["annotations"]
        assert ann["readOnlyHint"] is True and ann["destructiveHint"] is False
        assert tools[name]["inputSchema"]["properties"]["limit"]["maximum"] == 50
    tr = tools["get_my_top_tracks"]["inputSchema"]["properties"]["time_range"]
    assert set(tr["enum"]) == {"short_term", "medium_term", "long_term"}


async def test_top_tracks_returns_ranked_compact_tracks(mcp_client, spotify_api):
    route = spotify_api.get(f"{API_BASE}/me/top/tracks").respond(
        200, json={"items": [_track(), None], "total": 120, "next": "n"}
    )
    res = await mcp_client.call_tool("get_my_top_tracks", {"limit": 2})
    params = route.calls.last.request.url.params
    assert params["time_range"] == "short_term" and params["limit"] == "2"
    data = res.structured_content
    assert data["tracks"][0]["rank"] == 1
    assert data["tracks"][0]["uri"] == f"spotify:track:{TID}"
    assert "popularity" not in data["tracks"][0]
    assert data["next_offset"] == 2


async def test_top_tracks_rejects_unknown_time_range(mcp_client, spotify_api):
    route = spotify_api.get(f"{API_BASE}/me/top/tracks")
    with pytest.raises(ToolError):
        await mcp_client.call_tool("get_my_top_tracks", {"time_range": "forever"})
    assert route.call_count == 0


async def test_recently_played_returns_plays_and_cursor(mcp_client, spotify_api):
    spotify_api.get(f"{API_BASE}/me/player/recently-played").respond(
        200,
        json={
            "items": [{"track": _track(), "played_at": "2026-12-01T10:00:00Z"}, {"track": None}],
            "cursors": {"before": "1764583200000", "after": "x"},
            "next": "n",
        },
    )
    data = (await mcp_client.call_tool("get_recently_played", {})).structured_content
    assert len(data["tracks"]) == 1
    assert data["tracks"][0]["played_at"] == "2026-12-01T10:00:00Z"
    assert data["before"] == "1764583200000"


async def test_missing_scope_tells_agent_to_ask_for_login(mcp_client, spotify_api):
    spotify_api.get(f"{API_BASE}/me/top/tracks").respond(
        403, json={"error": {"status": 403, "message": "Insufficient client scope"}}
    )
    with pytest.raises(ToolError) as exc:
        await mcp_client.call_tool("get_my_top_tracks", {})
    msg = str(exc.value)
    assert "PERMISSION_DENIED" in msg and "login" in msg
    assert "{" not in msg
