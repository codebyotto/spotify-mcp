"""PKCE helpers, token storage/refresh, and the HTTP client's auth + error behaviour."""

import json
import stat
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from spotify_mcp.auth import (
    SCOPES,
    TOKEN_URL,
    Token,
    build_authorize_url,
    code_challenge_s256,
    load_settings,
    load_token,
    make_code_verifier,
    save_token,
)
from spotify_mcp.client import API_BASE
from spotify_mcp.errors import ErrorCategory, SpotifyError


# ------------------------------------------------------------------ PKCE / settings
def test_code_challenge_matches_rfc7636_example():
    # RFC 7636, Appendix B
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert code_challenge_s256(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_code_verifier_length_and_charset():
    v = make_code_verifier()
    assert 43 <= len(v) <= 128
    assert set(v) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def test_authorize_url_has_pkce_and_scopes(settings):
    url = build_authorize_url(settings, "chal", "st")
    q = parse_qs(urlparse(url).query)
    assert q["code_challenge_method"] == ["S256"]
    assert q["code_challenge"] == ["chal"]
    assert q["state"] == ["st"]
    assert q["redirect_uri"] == ["http://127.0.0.1:8888/callback"]
    assert set(q["scope"][0].split()) == set(SCOPES)


def test_missing_client_id_is_config_error(monkeypatch, tmp_path):
    monkeypatch.setattr("spotify_mcp.auth.PROJECT_DIR", tmp_path)  # no .env there
    monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
    with pytest.raises(SpotifyError) as exc:
        load_settings()
    assert exc.value.category is ErrorCategory.CONFIG_ERROR


# ------------------------------------------------------------------ token store
def test_saved_token_file_is_private(settings):
    save_token(settings.token_path, Token("a", "r", time.time() + 60))
    mode = stat.S_IMODE(settings.token_path.stat().st_mode)
    assert mode == 0o600
    assert load_token(settings.token_path).refresh_token == "r"


def test_missing_token_file_tells_user_to_log_in(settings):
    with pytest.raises(SpotifyError) as exc:
        load_token(settings.token_path)
    assert exc.value.category is ErrorCategory.AUTH_REQUIRED
    assert "spotify-mcp-login" in exc.value.to_agent_message()


# ------------------------------------------------------------------ client
async def test_request_sends_bearer_token(client, spotify_api):
    route = spotify_api.get(f"{API_BASE}/me").respond(200, json={"id": "me1"})
    assert (await client.request("GET", "/me")) == {"id": "me1"}
    assert route.calls.last.request.headers["Authorization"] == "Bearer valid-access"


async def test_401_triggers_refresh_and_retry_and_persists_rotated_token(
    client, spotify_api, settings
):
    spotify_api.get(f"{API_BASE}/me").mock(
        side_effect=[
            httpx.Response(401, json={"error": {"status": 401, "message": "expired"}}),
            httpx.Response(200, json={"id": "me1"}),
        ]
    )
    token_route = spotify_api.post(TOKEN_URL).respond(
        200, json={"access_token": "new-access", "refresh_token": "refresh-2", "expires_in": 3600}
    )
    assert (await client.request("GET", "/me")) == {"id": "me1"}
    form = parse_qs(token_route.calls.last.request.content.decode())
    assert form["grant_type"] == ["refresh_token"]
    assert form["refresh_token"] == ["refresh-1"]
    assert form["client_id"] == ["test-client-id"]
    saved = json.loads(settings.token_path.read_text())
    assert saved["access_token"] == "new-access"
    assert saved["refresh_token"] == "refresh-2"


async def test_refresh_keeps_old_refresh_token_if_not_rotated(client, spotify_api, settings):
    spotify_api.post(TOKEN_URL).respond(200, json={"access_token": "new", "expires_in": 3600})
    await client.tokens.refresh()
    assert json.loads(settings.token_path.read_text())["refresh_token"] == "refresh-1"


async def test_expired_token_is_refreshed_proactively(settings, spotify_api):
    save_token(settings.token_path, Token("old", "refresh-1", time.time() - 10))
    spotify_api.post(TOKEN_URL).respond(200, json={"access_token": "fresh", "expires_in": 3600})
    route = spotify_api.get(f"{API_BASE}/me").respond(200, json={"id": "me1"})
    from spotify_mcp.client import SpotifyClient

    async with httpx.AsyncClient() as http:
        await SpotifyClient(settings, http).request("GET", "/me")
    assert route.calls.last.request.headers["Authorization"] == "Bearer fresh"


async def test_revoked_refresh_token_is_auth_required(client, spotify_api):
    spotify_api.get(f"{API_BASE}/me").respond(401)
    spotify_api.post(TOKEN_URL).respond(400, json={"error": "invalid_grant"})
    with pytest.raises(SpotifyError) as exc:
        await client.request("GET", "/me")
    assert exc.value.category is ErrorCategory.AUTH_REQUIRED


async def test_network_error_is_upstream_unavailable(client, spotify_api):
    spotify_api.get(f"{API_BASE}/me").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(SpotifyError) as exc:
        await client.request("GET", "/me")
    assert exc.value.category is ErrorCategory.UPSTREAM_UNAVAILABLE
    assert exc.value.retryable


async def test_404_is_mapped_with_resource(client, spotify_api):
    spotify_api.get(f"{API_BASE}/playlists/0000000000000000000000").respond(
        404, json={"error": {"status": 404, "message": "Resource not found"}}
    )
    with pytest.raises(SpotifyError) as exc:
        await client.request(
            "GET", "/playlists/0000000000000000000000", resource="playlist '0000000000000000000000'"
        )
    assert exc.value.category is ErrorCategory.NOT_FOUND


async def test_me_is_cached(client, spotify_api):
    route = spotify_api.get(f"{API_BASE}/me").respond(200, json={"id": "me1"})
    await client.me()
    await client.me()
    assert route.call_count == 1


# ------------------------------------------------------------------ token refresh race
async def test_concurrent_401_triggers_single_refresh(client, spotify_api, settings):
    """When multiple concurrent requests get 401, only one refresh should happen."""
    # First call returns 401, second succeeds with new token
    call_count = {"n": 0}

    def me_side_effect(request):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return httpx.Response(401, json={"error": {"status": 401, "message": "expired"}})
        return httpx.Response(200, json={"id": "me1"})

    spotify_api.get(f"{API_BASE}/me").mock(side_effect=me_side_effect)

    token_route = spotify_api.post(TOKEN_URL).respond(
        200, json={"access_token": "new-access", "refresh_token": "refresh-2", "expires_in": 3600}
    )

    # Fire 5 concurrent requests - all should get 401 on first try
    import asyncio

    async def one_request():
        return await client.request("GET", "/me")

    results = await asyncio.gather(*[one_request() for _ in range(5)])

    # All should succeed with the same new token
    assert all(r == {"id": "me1"} for r in results)

    # Token endpoint should only be called ONCE despite 5 concurrent 401s
    assert token_route.call_count == 1

    # Verify the rotated token was saved
    saved = json.loads(settings.token_path.read_text())
    assert saved["access_token"] == "new-access"
    assert saved["refresh_token"] == "refresh-2"
