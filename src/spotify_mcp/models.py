"""Compact, agent-facing output models.

Spotify's raw responses carry many nested objects (images, external URLs,
hrefs, ...). The agent only needs names to show the user and identifiers to
pass to the next tool, so each model keeps just those. Field descriptions end
up in the tool's output schema, which tells the agent where each ID can be used.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class TrackSummary(BaseModel):
    uri: str = Field(
        description="Spotify track URI (spotify:track:…). Pass this to add_tracks_to_playlist.track_uris."
    )
    id: str = Field(description="Spotify track ID (the last part of the URI).")
    name: str
    artists: list[str]
    album: str
    duration: str = Field(description="Track length as m:ss.")
    explicit: bool


class RankedTrack(TrackSummary):
    rank: int = Field(description="1-based position in Spotify's ranking for this query.")


class SearchTracksResult(BaseModel):
    query: str
    total: int = Field(
        description="Total matches as reported by Spotify (approximate; can include duplicates)."
    )
    tracks: list[RankedTrack] = Field(description="Unique tracks in Spotify's ranking order.")
    duplicates_removed: int = Field(
        description="Tracks Spotify returned more than once in this call, which were dropped."
    )
    next_offset: int | None = Field(
        description="Pass as `offset` to continue after these results; null if there are no more."
    )


class PlaylistSummary(BaseModel):
    id: str = Field(
        description="Spotify playlist ID. Pass this to add_tracks_to_playlist.playlist_id."
    )
    name: str
    owner: str = Field(description="Owner's display name (or user ID if there is none).")
    item_count: int | None = Field(description="Number of tracks/episodes, if Spotify reports it.")
    can_edit: bool = Field(
        description="True if the current user owns or collaborates on the playlist, i.e. tracks can be added."
    )
    public: bool | None


class CreatedPlaylist(PlaylistSummary):
    warnings: list[str] = Field(
        default_factory=list,
        description="Differences between what was requested and what Spotify actually stored.",
    )


class MyPlaylistsResult(BaseModel):
    total: int = Field(description="Total playlists in the user's library.")
    playlists: list[PlaylistSummary]
    next_offset: int | None = Field(
        description="Pass as `offset` to get the next page; null if there are no more playlists."
    )


class PlayedTrack(TrackSummary):
    played_at: str = Field(description="When the user started playing it (ISO 8601, UTC).")


class RecentlyPlayedResult(BaseModel):
    tracks: list[PlayedTrack] = Field(description="Most recent first. A track can appear more than once.")
    before: str | None = Field(
        description="Pass as `before` to get older plays; null if Spotify reports no more."
    )


class TopTracksResult(BaseModel):
    time_range: str
    tracks: list[RankedTrack] = Field(description="The user's most played tracks, rank 1 = most played.")
    total: int = Field(description="Total top tracks Spotify has for this time range.")
    next_offset: int | None = Field(
        description="Pass as `offset` to get the next page; null if there are no more."
    )


class AddTracksResult(BaseModel):
    dry_run: bool = Field(description="True if nothing was changed (preview only).")
    playlist: PlaylistSummary
    tracks: list[TrackSummary] = Field(
        description="Tracks that would be added (dry run) or were added, in order."
    )
    position: int | None = Field(description="Insert index; null means appended at the end.")
    snapshot_id: str | None = Field(
        description="Playlist version after the change (only for real adds)."
    )
    warnings: list[str] = Field(default_factory=list)
    message: str = Field(description="What happened and what to do next.")


class RemoveTracksResult(BaseModel):
    dry_run: bool = Field(description="True if nothing was changed (preview only).")
    playlist: PlaylistSummary
    tracks: list[TrackSummary] = Field(description="Tracks that would be removed (dry run) or were removed, in order.")
    snapshot_id: str | None = Field(description="Playlist version after the change (only for real removes).")
    warnings: list[str] = Field(default_factory=list)
    message: str = Field(description="What happened and what to do next.")


# ----------------------------------------------------------------------------- mappers
def _format_duration(ms: int | None) -> str:
    if not ms:
        return "0:00"
    seconds = round(ms / 1000)
    return f"{seconds // 60}:{seconds % 60:02d}"


def track_summary(raw: dict[str, Any]) -> TrackSummary:
    return TrackSummary(
        uri=raw["uri"],
        id=raw["id"],
        name=raw.get("name", ""),
        artists=[a.get("name", "") for a in raw.get("artists") or []],
        album=(raw.get("album") or {}).get("name", ""),
        duration=_format_duration(raw.get("duration_ms")),
        explicit=bool(raw.get("explicit")),
    )


def playlist_item_count(raw: dict[str, Any]) -> int | None:
    """Feb 2026: the count is in `items.total`; `tracks.total` is deprecated but kept as a fallback."""
    for key in ("items", "tracks"):
        container = raw.get(key)
        if isinstance(container, dict) and isinstance(container.get("total"), int):
            return container["total"]
    return None


def playlist_summary(raw: dict[str, Any], my_user_id: str) -> PlaylistSummary:
    owner = raw.get("owner") or {}
    return PlaylistSummary(
        id=raw["id"],
        name=raw.get("name", ""),
        owner=owner.get("display_name") or owner.get("id") or "unknown",
        item_count=playlist_item_count(raw),
        can_edit=owner.get("id") == my_user_id or bool(raw.get("collaborative")),
        public=raw.get("public"),
    )


def next_offset(page: dict[str, Any], offset: int, limit: int, max_offset: int | None = None) -> int | None:
    """Offset of the next page, or None. Uses Spotify's `next` link as the source of truth."""
    if not page.get("next"):
        return None
    nxt = offset + limit
    if max_offset is not None and nxt > max_offset:
        return None
    return nxt
