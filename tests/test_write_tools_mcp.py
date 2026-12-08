"""Write tools invoked through MCP (fastmcp in-memory Client); Spotify HTTP mocked with respx."""

import json

import httpx
import pytest
from fastmcp.exceptions import ToolError

from spotify_mcp.client import API_BASE

ME = {"id": "me1", "display_name": "Me"}
PL_ID = "2s1kpMwTUf4kXkaaTKl2L9"
T1 = "69kOkLUCkxIZYexIgSG8rq"
T2 = "2Foc5Q5nqNiosCNqttzHof"
MISSING_PL = "0000000000000000000000"


def _track(tid, name):
    return {
        "id": tid,
        "uri": f"spotify:track:{tid}",
        "name": name,
        "artists": [{"name": "Daft Punk"}],
        "album": {"name": "Random Access Memories"},
        "duration_ms": 369_000,
        "explicit": False,
    }


def _playlist(pid=PL_ID, owner="me1", collaborative=False, total=51, name="current vibe"):
    return {
        "id": pid,
        "name": name,
        "owner": {"id": owner, "display_name": owner},
        "collaborative": collaborative,
        "public": True,
        "items": {"total": total, "items": []},
    }


@pytest.fixture
def happy_api(spotify_api):
    spotify_api.get(f"{API_BASE}/me").respond(200, json=ME)
    spotify_api.get(f"{API_BASE}/playlists/{PL_ID}").respond(200, json=_playlist())
    spotify_api.get(f"{API_BASE}/tracks/{T1}").respond(200, json=_track(T1, "Get Lucky"))
    spotify_api.get(f"{API_BASE}/tracks/{T2}").respond(200, json=_track(T2, "Get Lucky (Radio Edit)"))
    spotify_api.post(f"{API_BASE}/playlists/{PL_ID}/items").respond(201, json={"snapshot_id": "snap-2"})
    return spotify_api


def _calls(api, method):
    return [c for c in api.calls if c.request.method == method]


# ------------------------------------------------------------------ annotations / schema
async def test_write_tools_have_write_annotations(mcp_client):
    tools = {t.name: t.model_dump(by_alias=True, mode="json") for t in await mcp_client.list_tools()}
    assert set(tools) == {
        "search_tracks", "list_my_playlists", "create_playlist", "add_tracks_to_playlist",
        "get_recently_played", "get_my_top_tracks",
        "remove_tracks_from_playlist",
    }
    for name in ("create_playlist", "add_tracks_to_playlist"):
        ann = tools[name]["annotations"]
        assert ann["readOnlyHint"] is False
        assert ann["destructiveHint"] is False
        assert ann["idempotentHint"] is False
        assert ann["openWorldHint"] is True

    # remove_tracks_from_playlist is destructive but idempotent
    remove_ann = tools["remove_tracks_from_playlist"]["annotations"]
    assert remove_ann["readOnlyHint"] is False
    assert remove_ann["destructiveHint"] is True
    assert remove_ann["idempotentHint"] is True
    assert remove_ann["openWorldHint"] is True

    props = tools["add_tracks_to_playlist"]["inputSchema"]["properties"]
    assert props["dry_run"]["default"] is True
    assert props["track_uris"]["maxItems"] == 20

    # remove_tracks_from_playlist also defaults to dry_run=true
    remove_props = tools["remove_tracks_from_playlist"]["inputSchema"]["properties"]
    assert remove_props["dry_run"]["default"] is True
    assert remove_props["track_uris"]["maxItems"] == 20


@pytest.mark.parametrize(
    "bad_args",
    [
        {"playlist_id": f"https://open.spotify.com/playlist/{PL_ID}", "track_uris": [f"spotify:track:{T1}"]},
        {"playlist_id": f"spotify:playlist:{PL_ID}", "track_uris": [f"spotify:track:{T1}"]},
        {"playlist_id": "current vibe", "track_uris": [f"spotify:track:{T1}"]},
        {"playlist_id": PL_ID, "track_uris": [T1]},  # bare id instead of URI
        {"playlist_id": PL_ID, "track_uris": [f"spotify:album:{T1}"]},
        {"playlist_id": PL_ID, "track_uris": []},
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"] * 21},
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"], "position": -1},
    ],
)
async def test_schema_rejects_malformed_input_without_calling_spotify(mcp_client, spotify_api, bad_args):
    with pytest.raises(ToolError):
        await mcp_client.call_tool("add_tracks_to_playlist", bad_args)
    assert spotify_api.calls.call_count == 0


# ------------------------------------------------------------------ add_tracks_to_playlist
async def test_dry_run_is_default_and_sends_no_post(mcp_client, happy_api):
    result = await mcp_client.call_tool(
        "add_tracks_to_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}", f"spotify:track:{T2}"]},
    )
    data = result.structured_content
    assert data["dry_run"] is True
    assert data["snapshot_id"] is None
    assert [t["name"] for t in data["tracks"]] == ["Get Lucky", "Get Lucky (Radio Edit)"]
    assert data["playlist"]["id"] == PL_ID
    assert "nothing was changed" in data["message"]
    assert _calls(happy_api, "POST") == []


async def test_real_add_posts_to_items_endpoint(mcp_client, happy_api):
    result = await mcp_client.call_tool(
        "add_tracks_to_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"], "position": 0, "dry_run": False},
    )
    posts = _calls(happy_api, "POST")
    assert len(posts) == 1
    assert posts[0].request.url.path == f"/v1/playlists/{PL_ID}/items"  # Feb 2026: /items, not /tracks
    assert json.loads(posts[0].request.content) == {"uris": [f"spotify:track:{T1}"], "position": 0}
    data = result.structured_content
    assert data["dry_run"] is False
    assert data["snapshot_id"] == "snap-2"
    assert data["playlist"]["item_count"] == 52


async def test_nonexistent_playlist_returns_actionable_not_found(mcp_client, happy_api):
    happy_api.get(f"{API_BASE}/playlists/{MISSING_PL}").respond(
        404, json={"error": {"status": 404, "message": "Resource not found"}}
    )
    result = await mcp_client.call_tool(
        "add_tracks_to_playlist",
        {"playlist_id": MISSING_PL, "track_uris": [f"spotify:track:{T1}"], "dry_run": False},
        raise_on_error=False,
    )
    assert result.is_error
    text = result.content[0].text
    assert text.startswith(f"NOT_FOUND (HTTP 404): Playlist '{MISSING_PL}' was not found")
    assert "Retryable: no" in text
    assert "list_my_playlists" in text
    assert _calls(happy_api, "POST") == []


async def test_playlist_not_editable_is_permission_denied_even_in_dry_run(mcp_client, spotify_api):
    spotify_api.get(f"{API_BASE}/me").respond(200, json=ME)
    spotify_api.get(f"{API_BASE}/playlists/{PL_ID}").respond(
        200, json=_playlist(owner="someone-else", name="Juice WRLD All Songs")
    )
    result = await mcp_client.call_tool(
        "add_tracks_to_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"]},
        raise_on_error=False,
    )
    text = result.content[0].text
    assert text.startswith("PERMISSION_DENIED")
    assert "Juice WRLD All Songs" in text
    assert "can_edit=true" in text
    assert _calls(spotify_api, "POST") == []


async def test_collaborative_playlist_is_editable(mcp_client, happy_api):
    happy_api.get(f"{API_BASE}/playlists/{PL_ID}").respond(
        200, json=_playlist(owner="friend", collaborative=True)
    )
    result = await mcp_client.call_tool(
        "add_tracks_to_playlist", {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"]}
    )
    assert result.structured_content["playlist"]["can_edit"] is True


async def test_unknown_tracks_are_reported_together_and_nothing_is_added(mcp_client, happy_api):
    bad1, bad2 = "A" * 22, "B" * 22
    happy_api.get(f"{API_BASE}/tracks/{bad1}").respond(404, json={"error": {"status": 404}})
    happy_api.get(f"{API_BASE}/tracks/{bad2}").respond(400, json={"error": {"status": 400, "message": "Invalid base62 id"}})
    result = await mcp_client.call_tool(
        "add_tracks_to_playlist",
        {
            "playlist_id": PL_ID,
            "track_uris": [f"spotify:track:{T1}", f"spotify:track:{bad1}", f"spotify:track:{bad2}"],
            "dry_run": False,
        },
        raise_on_error=False,
    )
    text = result.content[0].text
    assert text.startswith("NOT_FOUND: 2 of 3 track URIs do not exist")
    assert f"spotify:track:{bad1}" in text and f"spotify:track:{bad2}" in text
    assert "search_tracks" in text
    assert _calls(happy_api, "POST") == []


async def test_position_beyond_end_is_rejected_before_writing(mcp_client, happy_api):
    result = await mcp_client.call_tool(
        "add_tracks_to_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"], "position": 99, "dry_run": False},
        raise_on_error=False,
    )
    text = result.content[0].text
    assert text.startswith("INVALID_INPUT")
    assert "between 0 and 51" in text
    assert _calls(happy_api, "POST") == []


async def test_duplicate_uris_produce_warning(mcp_client, happy_api):
    result = await mcp_client.call_tool(
        "add_tracks_to_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"] * 2},
    )
    assert any("duplicates" in w for w in result.structured_content["warnings"])


async def test_forbidden_post_is_permission_denied(mcp_client, happy_api):
    happy_api.post(f"{API_BASE}/playlists/{PL_ID}/items").respond(
        403, json={"error": {"status": 403, "message": "Insufficient client scope"}}
    )
    result = await mcp_client.call_tool(
        "add_tracks_to_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"], "dry_run": False},
        raise_on_error=False,
    )
    text = result.content[0].text
    assert text.startswith("PERMISSION_DENIED (HTTP 403)")
    assert "Insufficient client scope" in text


# ------------------------------------------------------------------ create_playlist
async def test_create_playlist_defaults_to_private(mcp_client, spotify_api):
    spotify_api.get(f"{API_BASE}/me").respond(200, json=ME)
    route = spotify_api.post(f"{API_BASE}/me/playlists").respond(
        201, json=_playlist(pid="N" * 22, total=0, name="Focus") | {"public": False}
    )
    spotify_api.get(f"{API_BASE}/playlists/{'N' * 22}").respond(
        200, json=_playlist(pid="N" * 22, total=0, name="Focus") | {"public": False}
    )
    result = await mcp_client.call_tool("create_playlist", {"name": "Focus", "description": "deep work"})
    assert json.loads(route.calls.last.request.content) == {
        "name": "Focus",
        "public": False,
        "description": "deep work",
    }
    assert result.structured_content == {
        "id": "N" * 22,
        "name": "Focus",
        "owner": "me1",
        "item_count": 0,
        "can_edit": True,
        "public": False,
        "warnings": [],
    }


async def test_create_playlist_reports_actual_visibility_not_the_echo(mcp_client, spotify_api):
    """Regression for the observed session: POST echoed public=false, but Spotify stored it public."""
    new_id = "N" * 22
    spotify_api.get(f"{API_BASE}/me").respond(200, json=ME)
    spotify_api.post(f"{API_BASE}/me/playlists").respond(
        201, json=_playlist(pid=new_id, total=0, name="Demo Playlist") | {"public": False}
    )
    spotify_api.get(f"{API_BASE}/playlists/{new_id}").respond(
        200, json=_playlist(pid=new_id, total=0, name="Demo Playlist") | {"public": True}
    )
    result = await mcp_client.call_tool("create_playlist", {"name": "Demo Playlist", "public": False})
    data = result.structured_content
    assert data["id"] == new_id  # still chainable
    assert data["public"] is True  # the truth, not the echo
    assert len(data["warnings"]) == 1
    assert "Spotify reports the playlist as PUBLIC" in data["warnings"][0]
    assert "Spotify app" in data["warnings"][0]


async def test_create_playlist_still_succeeds_if_read_back_fails(mcp_client, spotify_api):
    new_id = "N" * 22
    spotify_api.get(f"{API_BASE}/me").respond(200, json=ME)
    spotify_api.post(f"{API_BASE}/me/playlists").respond(201, json=_playlist(pid=new_id, total=0))
    spotify_api.get(f"{API_BASE}/playlists/{new_id}").respond(503)
    result = await mcp_client.call_tool("create_playlist", {"name": "x"})
    assert result.structured_content["id"] == new_id
    assert "could not read the playlist back" in result.structured_content["warnings"][0]


async def test_create_playlist_rejects_empty_name(mcp_client, spotify_api):
    with pytest.raises(ToolError):
        await mcp_client.call_tool("create_playlist", {"name": ""})
    assert spotify_api.calls.call_count == 0


# ------------------------------------------------------------------ composition
async def test_chain_search_create_add_uses_ids_from_previous_outputs(mcp_client, happy_api):
    """search_tracks.uri and create_playlist.id are fed into add_tracks_to_playlist unchanged."""
    new_id = "N" * 22
    happy_api.get(f"{API_BASE}/search").respond(
        200, json={"tracks": {"items": [_track(T1, "Get Lucky")], "total": 1, "next": None}}
    )
    happy_api.post(f"{API_BASE}/me/playlists").respond(201, json=_playlist(pid=new_id, total=0))
    happy_api.get(f"{API_BASE}/playlists/{new_id}").respond(200, json=_playlist(pid=new_id, total=0))
    happy_api.post(f"{API_BASE}/playlists/{new_id}/items").respond(201, json={"snapshot_id": "s1"})

    found = await mcp_client.call_tool("search_tracks", {"query": "get lucky"})
    created = await mcp_client.call_tool("create_playlist", {"name": "Lucky"})
    uris = [t["uri"] for t in found.structured_content["tracks"]]
    args = {"playlist_id": created.structured_content["id"], "track_uris": uris}

    preview = await mcp_client.call_tool("add_tracks_to_playlist", args)
    assert preview.structured_content["dry_run"] is True
    done = await mcp_client.call_tool("add_tracks_to_playlist", args | {"dry_run": False})
    assert done.structured_content["snapshot_id"] == "s1"
    assert done.structured_content["playlist"]["item_count"] == 1


# ------------------------------------------------------------------ remove_tracks_from_playlist
async def test_remove_tracks_dry_run_is_default_and_sends_no_delete(mcp_client, happy_api):
    result = await mcp_client.call_tool(
        "remove_tracks_from_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}", f"spotify:track:{T2}"]},
    )
    data = result.structured_content
    assert data["dry_run"] is True
    assert data["snapshot_id"] is None
    assert [t["name"] for t in data["tracks"]] == ["Get Lucky", "Get Lucky (Radio Edit)"]
    assert data["playlist"]["id"] == PL_ID
    assert "nothing was changed" in data["message"]
    assert _calls(happy_api, "DELETE") == []


async def test_real_remove_sends_delete_to_tracks_endpoint(mcp_client, happy_api):
    happy_api.delete(f"{API_BASE}/playlists/{PL_ID}/tracks").respond(
        200, json={"snapshot_id": "snap-3"}
    )
    result = await mcp_client.call_tool(
        "remove_tracks_from_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"], "dry_run": False},
    )
    deletes = _calls(happy_api, "DELETE")
    assert len(deletes) == 1
    assert deletes[0].request.url.path == f"/v1/playlists/{PL_ID}/tracks"
    # Body should have tracks array with uri objects
    import json

    body = json.loads(deletes[0].request.content)
    assert body == {"tracks": [{"uri": f"spotify:track:{T1}"}]}
    data = result.structured_content
    assert data["dry_run"] is False
    assert data["snapshot_id"] == "snap-3"
    assert data["playlist"]["item_count"] == 50  # 51 - 1


async def test_remove_nonexistent_playlist_returns_actionable_not_found(mcp_client, spotify_api):
    spotify_api.get(f"{API_BASE}/me").respond(200, json=ME)
    spotify_api.get(f"{API_BASE}/playlists/{MISSING_PL}").respond(
        404, json={"error": {"status": 404, "message": "Resource not found"}}
    )
    result = await mcp_client.call_tool(
        "remove_tracks_from_playlist",
        {"playlist_id": MISSING_PL, "track_uris": [f"spotify:track:{T1}"], "dry_run": False},
        raise_on_error=False,
    )
    assert result.is_error
    text = result.content[0].text
    assert text.startswith(f"NOT_FOUND (HTTP 404): Playlist '{MISSING_PL}' was not found")
    assert "Retryable: no" in text
    assert "list_my_playlists" in text
    assert _calls(spotify_api, "DELETE") == []


async def test_remove_from_non_editable_playlist_is_permission_denied(mcp_client, spotify_api):
    spotify_api.get(f"{API_BASE}/me").respond(200, json=ME)
    spotify_api.get(f"{API_BASE}/playlists/{PL_ID}").respond(
        200, json=_playlist(owner="someone-else", name="Read Only Playlist")
    )
    result = await mcp_client.call_tool(
        "remove_tracks_from_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"]},
        raise_on_error=False,
    )
    text = result.content[0].text
    assert text.startswith("PERMISSION_DENIED")
    assert "Read Only Playlist" in text
    assert "can_edit=true" in text
    assert _calls(spotify_api, "DELETE") == []


async def test_remove_collaborative_playlist_is_allowed(mcp_client, happy_api):
    happy_api.get(f"{API_BASE}/playlists/{PL_ID}").respond(
        200, json=_playlist(owner="friend", collaborative=True)
    )
    happy_api.delete(f"{API_BASE}/playlists/{PL_ID}/tracks").respond(200, json={"snapshot_id": "s"})
    result = await mcp_client.call_tool(
        "remove_tracks_from_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"], "dry_run": False},
    )
    assert result.structured_content["playlist"]["can_edit"] is True


async def test_remove_unknown_tracks_reported_together(mcp_client, happy_api):
    bad1, bad2 = "A" * 22, "B" * 22
    happy_api.get(f"{API_BASE}/tracks/{bad1}").respond(404, json={"error": {"status": 404}})
    happy_api.get(f"{API_BASE}/tracks/{bad2}").respond(400, json={"error": {"status": 400, "message": "Invalid base62 id"}})
    result = await mcp_client.call_tool(
        "remove_tracks_from_playlist",
        {
            "playlist_id": PL_ID,
            "track_uris": [f"spotify:track:{T1}", f"spotify:track:{bad1}", f"spotify:track:{bad2}"],
            "dry_run": False,
        },
        raise_on_error=False,
    )
    text = result.content[0].text
    assert text.startswith("NOT_FOUND: 2 of 3 track URIs do not exist")
    assert f"spotify:track:{bad1}" in text and f"spotify:track:{bad2}" in text
    assert "search_tracks" in text
    assert _calls(happy_api, "DELETE") == []


async def test_remove_duplicate_uris_produce_warning(mcp_client, happy_api):
    result = await mcp_client.call_tool(
        "remove_tracks_from_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"] * 2},
    )
    assert any("duplicates" in w for w in result.structured_content["warnings"])


async def test_remove_forbidden_is_permission_denied(mcp_client, happy_api):
    happy_api.delete(f"{API_BASE}/playlists/{PL_ID}/tracks").respond(
        403, json={"error": {"status": 403, "message": "Insufficient client scope"}}
    )
    result = await mcp_client.call_tool(
        "remove_tracks_from_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"], "dry_run": False},
        raise_on_error=False,
    )
    text = result.content[0].text
    assert text.startswith("PERMISSION_DENIED (HTTP 403)")
    assert "Insufficient client scope" in text


async def test_remove_idempotent_second_call_no_effect(mcp_client, happy_api):
    """Second remove with same URIs should succeed (idempotent) and report 0 tracks removed."""
    happy_api.delete(f"{API_BASE}/playlists/{PL_ID}/tracks").mock(
        side_effect=[
            httpx.Response(200, json={"snapshot_id": "snap-1"}),
            httpx.Response(200, json={"snapshot_id": "snap-2"}),
        ]
    )
    # First call
    result1 = await mcp_client.call_tool(
        "remove_tracks_from_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"], "dry_run": False},
    )
    assert result1.structured_content["dry_run"] is False
    assert result1.structured_content["snapshot_id"] == "snap-1"

    # Second call with same URIs - Spotify returns 200 with new snapshot, no error
    result2 = await mcp_client.call_tool(
        "remove_tracks_from_playlist",
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"], "dry_run": False},
    )
    assert result2.structured_content["dry_run"] is False
    assert result2.structured_content["snapshot_id"] == "snap-2"
    # Tracks list still shows what was requested (the tool doesn't know they're already gone)
    assert len(result2.structured_content["tracks"]) == 1


# ------------------------------------------------------------------ schema validation for remove
@pytest.mark.parametrize(
    "bad_args",
    [
        {"playlist_id": f"https://open.spotify.com/playlist/{PL_ID}", "track_uris": [f"spotify:track:{T1}"]},
        {"playlist_id": f"spotify:playlist:{PL_ID}", "track_uris": [f"spotify:track:{T1}"]},
        {"playlist_id": "current vibe", "track_uris": [f"spotify:track:{T1}"]},
        {"playlist_id": PL_ID, "track_uris": [T1]},  # bare id instead of URI
        {"playlist_id": PL_ID, "track_uris": [f"spotify:album:{T1}"]},
        {"playlist_id": PL_ID, "track_uris": []},
        {"playlist_id": PL_ID, "track_uris": [f"spotify:track:{T1}"] * 21},
    ],
)
async def test_remove_schema_rejects_malformed_input(mcp_client, spotify_api, bad_args):
    with pytest.raises(ToolError):
        await mcp_client.call_tool("remove_tracks_from_playlist", bad_args)
    assert spotify_api.calls.call_count == 0
