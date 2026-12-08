"""FastMCP server definition.

Tools are registered on the module-level ``mcp`` instance, so tests can connect
to it in memory (``fastmcp.Client(mcp)``) and ``main()`` can serve it over
stdio for Claude Code.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .client import SpotifyClient
from .errors import ErrorCategory, SpotifyError
from .models import (
    AddTracksResult,
    CreatedPlaylist,
    MyPlaylistsResult,
    PlayedTrack,
    RankedTrack,
    RecentlyPlayedResult,
    RemoveTracksResult,
    SearchTracksResult,
    TopTracksResult,
    TrackSummary,
    next_offset,
    playlist_summary,
    track_summary,
)

INSTRUCTIONS = """\
Spotify tools for finding music and building playlists for the signed-in user.
To learn the user's taste, use get_my_top_tracks / get_recently_played.
Typical chain: search_tracks -> (list_my_playlists | create_playlist) ->
add_tracks_to_playlist (dry_run=true first, then dry_run=false after the user
confirms). IDs and URIs must come from the outputs of these tools.
Use get_me to identify the current user. Use remove_tracks_from_playlist
to delete tracks from a playlist (dry_run=true first to preview).
"""

# mask_error_details: unexpected exceptions (bugs) reach the agent as a generic
# error instead of a stack trace. Our ToolErrors still go through unchanged.
mcp = FastMCP(name="spotify", instructions=INSTRUCTIONS, mask_error_details=True)

# ----------------------------------------------------------------------------- client
_client: SpotifyClient | None = None


def get_client() -> SpotifyClient:
    """Create the Spotify client on first use.

    The server can then start and list its tools even before the user has logged in.
    """
    global _client
    if _client is None:
        try:
            _client = SpotifyClient.from_env()
        except SpotifyError as exc:
            raise ToolError(exc.to_agent_message()) from None
    return _client


def set_client(client: SpotifyClient | None) -> None:
    """Inject a client (used by tests)."""
    global _client
    _client = client


@contextmanager
def agent_errors(hints: dict[ErrorCategory, str] | None = None) -> Iterator[None]:
    """Convert SpotifyError into a ToolError with a message written for the agent.

    ``hints`` gives a tool-specific next step per category, e.g. which tool
    supplies valid IDs. This overrides the generic default hint.
    """
    try:
        yield
    except SpotifyError as exc:
        if hints and exc.category in hints:
            exc = exc.with_hint(hints[exc.category])
        raise ToolError(exc.to_agent_message()) from None


READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,  # talks to an external service
)

SEARCH_MAX_OFFSET = 1000  # Spotify: offset range 0-1000
SPOTIFY_SEARCH_PAGE = 10  # Spotify: max `limit` per search request since Feb 2026
SEARCH_MAX_LIMIT = 30  # our tool fetches up to 3 pages internally


# ----------------------------------------------------------------------------- tools
@mcp.tool(annotations=READ_ONLY.model_copy(update={"title": "Search Spotify tracks"}))
async def search_tracks(
    query: Annotated[
        str,
        Field(
            min_length=1,
            max_length=200,
            description=(
                "Free-text search, e.g. 'bohemian rhapsody queen'. Field filters narrow results: "
                "artist:<name>, track:<title>, album:<name>, year:<YYYY or YYYY-YYYY>, genre:<name>."
            ),
        ),
    ],
    limit: Annotated[
        int,
        Field(
            ge=1,
            le=SEARCH_MAX_LIMIT,
            description=(
                f"Number of results to fetch (1-{SEARCH_MAX_LIMIT}). Ask for everything you need in "
                "one call instead of paging yourself; duplicates are removed within a call, so "
                "slightly fewer tracks may come back."
            ),
        ),
    ] = 5,
    offset: Annotated[
        int,
        Field(
            ge=0,
            le=SEARCH_MAX_OFFSET,
            description="Index of the first result; only needed to continue from `next_offset`.",
        ),
    ] = 0,
) -> SearchTracksResult:
    """Search the Spotify catalog for tracks.

    Returns unique, ranked, compact track entries. Each `uri` (spotify:track:…) can be passed
    directly to add_tracks_to_playlist.track_uris. Read-only; nothing in the user's account
    changes.
    """
    pages: list[dict] = []
    fetched = 0
    cursor = offset
    with agent_errors(
        {
            ErrorCategory.INVALID_INPUT: (
                "Rephrase the query: use plain words or valid filters such as "
                "artist:Name track:Title year:1990-1999."
            ),
        }
    ):
        # Spotify caps search at 10 results per request (Feb 2026), so fetch sequential pages here
        # instead of making the agent page. In the observed session that produced duplicates.
        while fetched < limit and cursor <= SEARCH_MAX_OFFSET:
            chunk = min(SPOTIFY_SEARCH_PAGE, limit - fetched)
            data = await get_client().request(
                "GET",
                "/search",
                params={"q": query, "type": "track", "limit": chunk, "offset": cursor},
                resource=f"search query {query!r}",
            )
            page = data.get("tracks") or {}
            pages.append(page)
            got = len(page.get("items") or [])
            fetched += got
            cursor += chunk
            if not page.get("next") or got == 0:
                break

    seen: set[str] = set()
    tracks: list[RankedTrack] = []
    duplicates = 0
    rank = offset
    for page in pages:
        for raw in page.get("items") or []:
            rank += 1
            if not raw or not raw.get("uri"):
                continue
            if raw["uri"] in seen:
                duplicates += 1
                continue
            seen.add(raw["uri"])
            tracks.append(RankedTrack(rank=rank, **track_summary(raw).model_dump()))

    last = pages[-1] if pages else {}
    more = bool(last.get("next")) and cursor <= SEARCH_MAX_OFFSET
    return SearchTracksResult(
        query=query,
        total=last.get("total", len(tracks)),
        tracks=tracks,
        duplicates_removed=duplicates,
        next_offset=cursor if more else None,
    )


@mcp.tool(annotations=READ_ONLY.model_copy(update={"title": "List my Spotify playlists"}))
async def list_my_playlists(
    limit: Annotated[
        int, Field(ge=1, le=50, description="Number of playlists to return (1-50).")
    ] = 20,
    offset: Annotated[
        int,
        Field(
            ge=0,
            le=100_000,
            description="Index of the first playlist; use `next_offset` from a previous call to page.",
        ),
    ] = 0,
) -> MyPlaylistsResult:
    """List playlists in the signed-in user's library (owned, collaborative and followed).

    Each playlist's `id` is the playlist_id for add_tracks_to_playlist. Only playlists with
    `can_edit: true` (owned by the user or collaborative) accept new tracks. Read-only.
    """
    with agent_errors():
        me = await get_client().me()
        data = await get_client().request(
            "GET",
            "/me/playlists",
            params={"limit": limit, "offset": offset},
            resource="your playlists",
        )
    items = [p for p in data.get("items") or [] if p and p.get("id")]
    return MyPlaylistsResult(
        total=data.get("total", len(items)),
        playlists=[playlist_summary(p, me.get("id", "")) for p in items],
        next_offset=next_offset(data, offset, limit),
    )

MISSING_SCOPE_HINT = (
    "Do not retry. The login probably predates the listening-history scopes "
    "(user-read-recently-played, user-top-read); ask the user to run the login command again."
)


@mcp.tool(annotations=READ_ONLY.model_copy(update={"title": "Get my recently played tracks"}))
async def get_recently_played(
    limit: Annotated[
        int, Field(ge=1, le=50, description="Number of plays to return (1-50).")
    ] = 50,
    before: Annotated[
        str | None,
        Field(
            pattern=r"^\d{1,16}$",
            description="Unix ms cursor: the `before` value from a previous call, to get older plays.",
        ),
    ] = None,
) -> RecentlyPlayedResult:
    """List the signed-in user's recently played tracks (Spotify keeps only the last ~50 plays).

    Each `uri` can be passed to add_tracks_to_playlist.track_uris. Read-only.
    For "what does the user listen to over the last weeks", prefer get_my_top_tracks.
    """
    params: dict = {"limit": limit}
    if before is not None:
        params["before"] = before
    with agent_errors({ErrorCategory.PERMISSION_DENIED: MISSING_SCOPE_HINT}):
        data = await get_client().request(
            "GET", "/me/player/recently-played", params=params, resource="your recently played tracks"
        )
    tracks = [
        PlayedTrack(played_at=item.get("played_at", ""), **track_summary(item["track"]).model_dump())
        for item in data.get("items") or []
        if item and (item.get("track") or {}).get("uri")
    ]
    cursors = data.get("cursors") or {}
    return RecentlyPlayedResult(
        tracks=tracks, before=cursors.get("before") if data.get("next") else None
    )


@mcp.tool(annotations=READ_ONLY.model_copy(update={"title": "Get my top tracks"}))
async def get_my_top_tracks(
    time_range: Annotated[
        Literal["short_term", "medium_term", "long_term"],
        Field(
            description=(
                "short_term: about the last 4 weeks; medium_term: about 6 months; "
                "long_term: about a year."
            )
        ),
    ] = "short_term",
    limit: Annotated[int, Field(ge=1, le=50, description="Number of tracks (1-50).")] = 50,
    offset: Annotated[
        int,
        Field(ge=0, le=49, description="Index of the first track; use `next_offset` to page."),
    ] = 0,
) -> TopTracksResult:
    """List the signed-in user's most played tracks for a time range, ranked by Spotify.

    Each `uri` can be passed to add_tracks_to_playlist.track_uris. Read-only.
    """
    with agent_errors({ErrorCategory.PERMISSION_DENIED: MISSING_SCOPE_HINT}):
        data = await get_client().request(
            "GET",
            "/me/top/tracks",
            params={"time_range": time_range, "limit": limit, "offset": offset},
            resource="your top tracks",
        )
    tracks = [
        RankedTrack(rank=offset + i + 1, **track_summary(raw).model_dump())
        for i, raw in enumerate(data.get("items") or [])
        if raw and raw.get("uri")
    ]
    return TopTracksResult(
        time_range=time_range,
        tracks=tracks,
        total=data.get("total", len(tracks)),
        next_offset=next_offset(data, offset, limit),
    )


WRITE_ADDITIVE = ToolAnnotations(
    read_only_hint=False,
    # Only adds data; nothing existing is overwritten or removed.
    destructive_hint=False,
    # Repeating the call creates another playlist / adds the tracks again.
    idempotent_hint=False,
    open_world_hint=True,
)

WRITE_DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    # Removes data from the user's playlist.
    destructive_hint=True,
    # Repeating the same call with same URIs has no further effect (idempotent for those URIs).
    idempotent_hint=True,
    open_world_hint=True,
)

PLAYLIST_ID_PATTERN = r"^[0-9A-Za-z]{22}$"
TRACK_URI_PATTERN = r"^spotify:track:[0-9A-Za-z]{22}$"
MAX_TRACKS_PER_CALL = 20
_TRACK_LOOKUP_CONCURRENCY = 5

PLAYLIST_ID_HINTS = {
    ErrorCategory.NOT_FOUND: (
        "Do not retry with the same playlist_id. Call list_my_playlists and use the `id` of a "
        "playlist with can_edit=true, or create one with create_playlist."
    ),
    ErrorCategory.PERMISSION_DENIED: (
        "Do not retry. Pick a playlist with can_edit=true from list_my_playlists, or create a "
        "new one with create_playlist."
    ),
}


@mcp.tool(
    annotations=WRITE_ADDITIVE.model_copy(update={"title": "Create a Spotify playlist"})
)
async def create_playlist(
    name: Annotated[
        str, Field(min_length=1, max_length=100, description="Playlist name shown in Spotify.")
    ],
    description: Annotated[
        str, Field(max_length=300, description="Optional playlist description.")
    ] = "",
    public: Annotated[
        bool,
        Field(
            description=(
                "Requested visibility (default private). Spotify does not reliably honour "
                "public=false; the result's `public` and `warnings` report what Spotify actually "
                "stored."
            )
        ),
    ] = False,
) -> CreatedPlaylist:
    """Create a new, empty playlist owned by the signed-in user.

    WRITE: this changes the user's Spotify account immediately and cannot be undone by these
    tools. Calling it twice creates two playlists. Only call it when the user asked for a *new*
    playlist; to extend an existing one, use list_my_playlists instead.
    The returned `id` is the playlist_id for add_tracks_to_playlist. Check `warnings` and tell
    the user about them before adding tracks.
    """
    body: dict = {"name": name, "public": public}
    if description:
        body["description"] = description
    client = get_client()
    with agent_errors(
        {
            ErrorCategory.PERMISSION_DENIED: (
                "Do not retry. The login may lack the playlist-modify-private/public scope; "
                "ask the user to run the login command again."
            )
        }
    ):
        me = await client.me()
        raw = await client.request(
            "POST", "/me/playlists", json=body, resource=f"new playlist {name!r}"
        )

    # The POST response echoes the *requested* visibility. In the observed session it said
    # public=false although Spotify had stored the playlist as public, and the agent passed that
    # false claim on. So read the playlist back and report what Spotify actually stored.
    warnings: list[str] = []
    try:
        stored = await client.request(
            "GET", f"/playlists/{raw['id']}", resource=f"playlist '{raw['id']}'"
        )
    except SpotifyError as exc:
        stored = raw
        warnings.append(
            f"Created, but could not read the playlist back to verify its settings ({exc.category}); "
            "visibility shown is what was requested, not confirmed."
        )
    summary = playlist_summary(stored, me.get("id", ""))
    if summary.public is not None and summary.public != public:
        actual = "PUBLIC" if summary.public else "private"
        warnings.append(
            f"Requested public={str(public).lower()}, but Spotify reports the playlist as {actual}. "
            "These tools cannot change visibility (Spotify ignores it via the API). Tell the user; "
            "they can change it in the Spotify app (playlist menu -> Make private/public)."
        )
    return CreatedPlaylist(
        **summary.model_dump(exclude={"item_count"}),
        item_count=summary.item_count or 0,
        warnings=warnings,
    )


async def _resolve_tracks(client: SpotifyClient, uris: list[str]) -> list[TrackSummary]:
    """Look up each track. Spotify removed batch GET /tracks in Feb 2026, so this is one call per track.

    Unknown or invalid URIs are collected and reported together, so the agent can fix all of
    them in one step instead of finding them one error at a time.
    """
    sem = asyncio.Semaphore(_TRACK_LOOKUP_CONCURRENCY)

    async def one(uri: str) -> TrackSummary | SpotifyError:
        track_id = uri.rsplit(":", 1)[1]
        async with sem:
            try:
                raw = await client.request("GET", f"/tracks/{track_id}", resource=f"track {uri}")
            except SpotifyError as exc:
                if exc.category in (ErrorCategory.NOT_FOUND, ErrorCategory.INVALID_INPUT):
                    return exc
                raise
        return track_summary(raw)

    results = await asyncio.gather(*(one(u) for u in uris))
    missing = [u for u, r in zip(uris, results) if isinstance(r, SpotifyError)]
    if missing:
        raise SpotifyError(
            ErrorCategory.NOT_FOUND,
            f"{len(missing)} of {len(uris)} track URIs do not exist on Spotify: "
            f"{', '.join(missing)}. Nothing was added.",
            hint=(
                "Do not retry these URIs. Remove them, or replace them with `uri` values "
                "returned by search_tracks, then call again."
            ),
        )
    return [r for r in results if isinstance(r, TrackSummary)]


@mcp.tool(
    annotations=WRITE_ADDITIVE.model_copy(
        update={"title": "Add tracks to a playlist (dry run by default)"}
    )
)
async def add_tracks_to_playlist(
    playlist_id: Annotated[
        str,
        Field(
            pattern=PLAYLIST_ID_PATTERN,
            description=(
                "22-character Spotify playlist ID: the `id` field from list_my_playlists or "
                "create_playlist (not a name, URL or spotify:playlist: URI). The playlist must "
                "have can_edit=true."
            ),
        ),
    ],
    track_uris: Annotated[
        list[Annotated[str, Field(pattern=TRACK_URI_PATTERN)]],
        Field(
            min_length=1,
            max_length=MAX_TRACKS_PER_CALL,
            description=(
                "Track URIs (spotify:track:<22-char id>) taken from the `uri` field of "
                f"search_tracks results. 1-{MAX_TRACKS_PER_CALL} per call, added in this order."
            ),
        ),
    ],
    position: Annotated[
        int | None,
        Field(
            ge=0,
            description="Zero-based insert index; omit (null) to append at the end of the playlist.",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        Field(
            description=(
                "true (default): only validate and preview; nothing changes. false: actually add "
                "the tracks. Use false only after showing the preview to the user and getting "
                "confirmation."
            )
        ),
    ] = True,
) -> AddTracksResult:
    """Preview (dry_run=true, the default) or perform adding tracks to one of the user's playlists.

    Both modes check that the playlist exists, that the user can edit it, and that every track
    URI exists, and they return the resolved track names. A dry run changes nothing.
    With dry_run=false the tracks are added to the live playlist. This is not idempotent:
    repeating the call adds the tracks again as duplicates.
    Recommended flow: search_tracks -> list_my_playlists/create_playlist -> this tool with
    dry_run=true -> user confirms -> same arguments with dry_run=false.
    """
    client = get_client()
    with agent_errors(PLAYLIST_ID_HINTS):
        me = await client.me()
        raw_playlist = await client.request(
            "GET", f"/playlists/{playlist_id}", resource=f"playlist '{playlist_id}'"
        )
        playlist = playlist_summary(raw_playlist, me.get("id", ""))
        if not playlist.can_edit:
            raise SpotifyError(
                ErrorCategory.PERMISSION_DENIED,
                f"Playlist {playlist.name!r} ({playlist_id}) is owned by {playlist.owner} and is not "
                "collaborative, so the user cannot add tracks to it. Nothing was added.",
            )
        if position is not None and playlist.item_count is not None and position > playlist.item_count:
            raise SpotifyError(
                ErrorCategory.INVALID_INPUT,
                f"position {position} is beyond the end of playlist {playlist.name!r}, which has "
                f"{playlist.item_count} items. Nothing was added.",
                hint=f"Use a position between 0 and {playlist.item_count}, or omit it to append.",
            )

    with agent_errors():
        tracks = await _resolve_tracks(client, track_uris)

    warnings: list[str] = []
    dupes = sorted({u for u in track_uris if track_uris.count(u) > 1})
    if dupes:
        warnings.append(f"track_uris contains duplicates, which will be added more than once: {dupes}")

    where = "at the end" if position is None else f"at position {position}"
    if dry_run:
        return AddTracksResult(
            dry_run=True,
            playlist=playlist,
            tracks=tracks,
            position=position,
            snapshot_id=None,
            warnings=warnings,
            message=(
                f"Dry run: nothing was changed. Would add {len(tracks)} track(s) to "
                f"{playlist.name!r} {where}. Show this to the user; if they confirm, call again "
                "with the same arguments and dry_run=false."
            ),
        )

    body: dict = {"uris": track_uris}
    if position is not None:
        body["position"] = position
    with agent_errors(PLAYLIST_ID_HINTS):
        result = await client.request(
            "POST", f"/playlists/{playlist_id}/items", json=body, resource=f"playlist '{playlist_id}'"
        )
    if playlist.item_count is not None:
        playlist.item_count += len(track_uris)
    return AddTracksResult(
        dry_run=False,
        playlist=playlist,
        tracks=tracks,
        position=position,
        snapshot_id=result.get("snapshot_id"),
        warnings=warnings,
        message=(
            f"Added {len(tracks)} track(s) to {playlist.name!r} {where}. Do not call again with "
            "the same arguments unless the user wants duplicates."
        ),
    )


# ----------------------------------------------------------------------------- remove_tracks_from_playlist
MAX_REMOVE_TRACKS_PER_CALL = 20
REMOVE_TRACK_URI_PATTERN = r"^spotify:track:[0-9A-Za-z]{22}$"


@mcp.tool(
    annotations=WRITE_DESTRUCTIVE.model_copy(update={"title": "Remove tracks from a playlist (dry run by default)"})
)
async def remove_tracks_from_playlist(
    playlist_id: Annotated[
        str,
        Field(
            pattern=PLAYLIST_ID_PATTERN,
            description=(
                "22-character Spotify playlist ID: the `id` field from list_my_playlists or "
                "create_playlist (not a name, URL or spotify:playlist: URI). The playlist must "
                "have can_edit=true."
            ),
        ),
    ],
    track_uris: Annotated[
        list[Annotated[str, Field(pattern=REMOVE_TRACK_URI_PATTERN)]],
        Field(
            min_length=1,
            max_length=MAX_REMOVE_TRACKS_PER_CALL,
            description=(
                "Track URIs (spotify:track:<22-char id>) to remove. 1-20 per call. "
                "All occurrences of each URI will be removed from the playlist."
            ),
        ),
    ],
    dry_run: Annotated[
        bool,
        Field(
            description=(
                "true (default): only validate and preview; nothing changes. false: actually remove "
                "the tracks. Use false only after showing the preview to the user and getting "
                "confirmation."
            )
        ),
    ] = True,
) -> RemoveTracksResult:
    """Preview (dry_run=true, the default) or perform removing tracks from one of the user's playlists.

    Both modes check that the playlist exists, that the user can edit it, and that every track
    URI exists. A dry run changes nothing. With dry_run=false the tracks are removed from the
    live playlist. This is idempotent for the given URIs: repeating the call with the same URIs
    has no further effect once they're gone.
    Recommended flow: list_my_playlists/get_playlist_tracks -> this tool with
    dry_run=true -> user confirms -> same arguments with dry_run=false.
    """
    client = get_client()
    with agent_errors(PLAYLIST_ID_HINTS):
        me = await client.me()
        raw_playlist = await client.request(
            "GET", f"/playlists/{playlist_id}", resource=f"playlist '{playlist_id}'"
        )
        playlist = playlist_summary(raw_playlist, me.get("id", ""))
        if not playlist.can_edit:
            raise SpotifyError(
                ErrorCategory.PERMISSION_DENIED,
                f"Playlist {playlist.name!r} ({playlist_id}) is owned by {playlist.owner} and is not "
                "collaborative, so the user cannot remove tracks from it. Nothing was removed.",
            )

    with agent_errors():
        tracks = await _resolve_tracks(client, track_uris)

    warnings: list[str] = []
    dupes = sorted({u for u in track_uris if track_uris.count(u) > 1})
    if dupes:
        warnings.append(f"track_uris contains duplicates; each unique URI will be removed once: {dupes}")

    if dry_run:
        return RemoveTracksResult(
            dry_run=True,
            playlist=playlist,
            tracks=tracks,
            snapshot_id=None,
            warnings=warnings,
            message=(
                f"Dry run: nothing was changed. Would remove {len(tracks)} unique track(s) from "
                f"{playlist.name!r}. Show this to the user; if they confirm, call again "
                "with the same arguments and dry_run=false."
            ),
        )

    # Spotify's remove endpoint uses POST /playlists/{id}/tracks with "tracks" array of objects
    # Each object: {"uri": "spotify:track:...", "positions": [optional list of indices]}
    # We omit positions to remove all occurrences.
    body: dict = {"tracks": [{"uri": uri} for uri in track_uris]}
    with agent_errors(PLAYLIST_ID_HINTS):
        result = await client.request(
            "DELETE", f"/playlists/{playlist_id}/tracks", json=body, resource=f"playlist '{playlist_id}'"
        )
    if playlist.item_count is not None:
        playlist.item_count = max(0, playlist.item_count - len(tracks))
    return RemoveTracksResult(
        dry_run=False,
        playlist=playlist,
        tracks=tracks,
        snapshot_id=result.get("snapshot_id"),
        warnings=warnings,
        message=(
            f"Removed {len(tracks)} track(s) from {playlist.name!r}. "
            "Repeating with the same URIs will have no further effect."
        ),
    )


def main() -> None:
    """Entry point for `uv run spotify-mcp`: serve over stdio."""
    mcp.run()  # stdio is FastMCP's default transport


if __name__ == "__main__":
    main()
