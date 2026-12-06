"""Shared fixtures. All Spotify HTTP traffic is mocked with respx; no network, no real credentials."""

import time
from pathlib import Path

import httpx
import pytest
import respx

from spotify_mcp.auth import Settings, Token, save_token
from spotify_mcp.client import SpotifyClient


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        client_id="test-client-id",
        redirect_uri="http://127.0.0.1:8888/callback",
        token_path=tmp_path / ".spotify_token.json",
    )


@pytest.fixture
def stored_token(settings: Settings) -> Token:
    token = Token(
        access_token="valid-access",
        refresh_token="refresh-1",
        expires_at=time.time() + 3600,
        scope="playlist-read-private",
    )
    save_token(settings.token_path, token)
    return token


@pytest.fixture
def spotify_api():
    """respx router for api.spotify.com + accounts.spotify.com; unmatched requests fail the test."""
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        yield router


@pytest.fixture
async def client(settings, stored_token, spotify_api):
    c = SpotifyClient(settings, httpx.AsyncClient())
    yield c
    await c.aclose()


@pytest.fixture
async def mcp_client(client):
    """In-memory MCP client connected to the real server object, with the mocked Spotify client injected."""
    from fastmcp import Client

    from spotify_mcp import server

    server.set_client(client)
    async with Client(server.mcp) as c:
        yield c
    server.set_client(None)
