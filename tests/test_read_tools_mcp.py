"""Read tools invoked through MCP (fastmcp in-memory Client); Spotify HTTP mocked with respx."""

import httpx
import pytest
from fastmcp.exceptions import ToolError

from spotify_mcp.client import API_BASE

ME = {"id": "me1", "display_name": "Me"}
TRACK_ID = "4uLU6hMCjMI75M1A2tKUQC"


def _track(tid=TRACK_ID, name="Never Gonna Give You Up"):
    return {
        "id": tid,
        "uri": f"spotify:track:{tid}",
        "name": name,
        "artists": [{"name": "Rick Astley", "id": "x", "uri": "spotify:artist:x"}],
        "album": {"name": "Whenever You Need Somebody", "images": [{"url": "u"}]},
        "duration_ms": 213573,
        "explicit": False,
        "external_urls": {"spotify": "https://open.spotify.com/track/x"},
        "href": "https://api.spotify.com/v1/tracks/x",
    }


def _playlist(pid, name, owner_id, collaborative=False, total=3):
    return {
        "id": pid,
        "name": name,
        "owner": {"id": owner_id, "display_name": owner_id.upper()},
        "collaborative": collaborative,
        "public": False,
        "items": {"href": "h", "total": total},
        "tracks": {"href": "h", "total": total},
        "images": [],
        "snapshot_id": "s",
    }


# ------------------------------------------------------------------ discovery / schema
async def test_tools_are_listed_with_annotations_and_constraints(mcp_client):
    tools = {t.name: t for t in await mcp_client.list_tools()}
    assert {"search_tracks", "list_my_playlists"} <= set(tools)

    # Check the wire format, i.e. exactly what Claude Code receives (camelCase per the MCP spec).
    search = tools["search_tracks"].model_dump(by_alias=True, mode="json")
    assert search["annotations"] == {
        "title": "Search Spotify tracks",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
    limit = search["inputSchema"]["properties"]["limit"]
    assert (limit["minimum"], limit["maximum"]) == (1, 30)
    assert "add_tracks_to_playlist" in search["description"]

    playlists = tools["list_my_playlists"].model_dump(by_alias=True, mode="json")
    assert playlists["annotations"]["readOnlyHint"] is True
    assert playlists["inputSchema"]["properties"]["limit"]["maximum"] == 50


async def test_schema_rejects_out_of_range_limit_before_calling_spotify(mcp_client, spotify_api):
    route = spotify_api.get(f"{API_BASE}/search")
    with pytest.raises(ToolError):
        await mcp_client.call_tool("search_tracks", {"query": "x", "limit": 50})
    assert route.call_count == 0


# ------------------------------------------------------------------ search_tracks
async def test_search_tracks_returns_compact_tracks(mcp_client, spotify_api):
    route = spotify_api.get(f"{API_BASE}/search").respond(
        200,
        json={
            "tracks": {
                "items": [_track(), None],  # Spotify can return null entries
                "total": 42,
                "limit": 2,
                "offset": 0,
                "next": "https://api.spotify.com/v1/search?offset=2",
            }
        },
    )
    result = await mcp_client.call_tool("search_tracks", {"query": "rick astley", "limit": 2})

    params = route.calls.last.request.url.params
    assert params["q"] == "rick astley"
    assert params["type"] == "track"
    assert params["limit"] == "2"

    data = result.structured_content
    assert data["total"] == 42
    assert data["next_offset"] == 2
    assert data["duplicates_removed"] == 0
    assert data["tracks"] == [
        {
            "rank": 1,
            "uri": f"spotify:track:{TRACK_ID}",
            "id": TRACK_ID,
            "name": "Never Gonna Give You Up",
            "artists": ["Rick Astley"],
            "album": "Whenever You Need Somebody",
            "duration": "3:34",
            "explicit": False,
        }
    ]


async def test_search_last_page_has_no_next_offset(mcp_client, spotify_api):
    spotify_api.get(f"{API_BASE}/search").respond(
        200, json={"tracks": {"items": [_track()], "total": 1, "next": None}}
    )
    result = await mcp_client.call_tool("search_tracks", {"query": "x"})
    assert result.structured_content["next_offset"] is None


async def test_search_rate_limit_is_reported_as_retryable(mcp_client, spotify_api):
    spotify_api.get(f"{API_BASE}/search").respond(
        429, json={"error": {"status": 429, "message": "API rate limit exceeded"}},
        headers={"Retry-After": "5"},
    )
    result = await mcp_client.call_tool("search_tracks", {"query": "x"}, raise_on_error=False)
    assert result.is_error
    text = result.content[0].text
    assert text.startswith("RATE_LIMITED (HTTP 429)")
    assert "Retryable: yes (after 5s)" in text


# ------------------------------------------------------------------ list_my_playlists
async def test_list_my_playlists_computes_can_edit(mcp_client, spotify_api):
    spotify_api.get(f"{API_BASE}/me").respond(200, json=ME)
    spotify_api.get(f"{API_BASE}/me/playlists").respond(
        200,
        json={
            "items": [
                _playlist("A" * 22, "Mine", "me1", total=7),
                _playlist("B" * 22, "Shared", "friend", collaborative=True),
                _playlist("C" * 22, "Followed", "spotify"),
            ],
            "total": 3,
            "next": None,
        },
    )
    result = await mcp_client.call_tool("list_my_playlists", {})
    pls = {p["name"]: p for p in result.structured_content["playlists"]}
    assert pls["Mine"] == {
        "id": "A" * 22,
        "name": "Mine",
        "owner": "ME1",
        "item_count": 7,
        "can_edit": True,
        "public": False,
    }
    assert pls["Shared"]["can_edit"] is True
    assert pls["Followed"]["can_edit"] is False
    assert result.structured_content["next_offset"] is None


async def test_list_my_playlists_without_login_tells_agent_to_ask_user(
    mcp_client, client, settings
):
    # Simulate "never logged in": no token file and nothing cached in memory.
    settings.token_path.unlink()
    client.tokens._token = None
    result = await mcp_client.call_tool("list_my_playlists", {}, raise_on_error=False)
    assert result.is_error
    text = result.content[0].text
    assert text.startswith("AUTH_REQUIRED")
    assert "spotify-mcp-login" in text


async def test_search_pages_internally_and_removes_duplicates(mcp_client, spotify_api):
    """Regression for the observed 'top 15 lofi' session.

    The agent paged by hand, and Spotify's page 2 repeated tracks from page 1. Now one call with
    limit=15 fetches both pages, keeps Spotify's ranking and drops the repeats.
    """
    page1 = [_track(f"{i:0>22}", f"t{i}") for i in range(10)]
    page2 = [_track(f"{8:0>22}", "t8"), _track(f"{9:0>22}", "t9")] + [
        _track(f"{i:0>22}", f"t{i}") for i in range(10, 13)
    ]
    route = spotify_api.get(f"{API_BASE}/search").mock(
        side_effect=[
            httpx.Response(200, json={"tracks": {"items": page1, "total": 15, "next": "n"}}),
            httpx.Response(200, json={"tracks": {"items": page2, "total": 15, "next": None}}),
        ]
    )
    result = await mcp_client.call_tool("search_tracks", {"query": "lofi", "limit": 15})

    sent = [(c.request.url.params["offset"], c.request.url.params["limit"]) for c in route.calls]
    assert sent == [("0", "10"), ("10", "5")]  # never more than Spotify's 10 per request
    data = result.structured_content
    assert [t["name"] for t in data["tracks"]] == [f"t{i}" for i in range(13)]
    assert [t["rank"] for t in data["tracks"]][-3:] == [13, 14, 15]
    assert data["duplicates_removed"] == 2
    assert data["next_offset"] is None


# ------------------------------------------------------------------ large playlist pagination
async def test_list_my_playlists_handles_large_item_count(mcp_client, spotify_api):
    """Playlist with 1000+ tracks should report item_count correctly (uses items.total)."""
    spotify_api.get(f"{API_BASE}/me").respond(200, json=ME)
    large_pl = _playlist("L" * 22, "Huge Playlist", "me1", total=1500)
    spotify_api.get(f"{API_BASE}/me/playlists").respond(
        200, json={"items": [large_pl], "total": 1, "next": None}
    )
    result = await mcp_client.call_tool("list_my_playlists", {})
    data = result.structured_content
    assert data["playlists"][0]["item_count"] == 1500
    assert data["playlists"][0]["can_edit"] is True


async def test_add_tracks_to_playlist_validates_position_against_large_count(mcp_client, spotify_api):
    """Position validation should work with large playlists (1000+ items)."""
    PL_ID = "P" * 22
    T1 = "T" * 22
    spotify_api.get(f"{API_BASE}/me").respond(200, json=ME)
    # Playlist with 2000 items
    spotify_api.get(f"{API_BASE}/playlists/{PL_ID}").respond(
        200, json=_playlist(PL_ID, "Large", "me1", total=2000)
    )
    spotify_api.get(f"{API_BASE}/tracks/{T1}").respond(200, json=_track(T1, "Track"))

    # Position at end should work
    result = await mcp_client.call_tool(
        "add_tracks_to_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"], "position": 2000},
    )
    assert result.structured_content["position"] == 2000

    # Position beyond end should be rejected
    result = await mcp_client.call_tool(
        "add_tracks_to_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"], "position": 2001, "dry_run": False},
        raise_on_error=False,
    )
    assert result.is_error
    assert "between 0 and 2000" in result.content[0].text
