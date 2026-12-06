"""Spotify OAuth: Authorization Code with PKCE, token storage and refresh.

Why PKCE: the server only needs the public Client ID. There is no client secret
that could leak through `.mcp.json` or the repo.

Why a separate login command: an MCP stdio server cannot run an interactive
browser login in the middle of a tool call. The user runs
``spotify-mcp-login`` once. It stores the refresh token in a git-ignored JSON
file (mode 0600), and the server refreshes access tokens from it on its own.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import time
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from dotenv import load_dotenv

from .errors import ErrorCategory, SpotifyError

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
SCOPES = (
    "playlist-read-private",
    "playlist-read-collaborative",
    "playlist-modify-private",
    "playlist-modify-public",
    "user-read-private",
    "user-read-recently-played",
    "user-top-read",
)
# src/spotify_mcp/auth.py -> parents[2] is the project root
PROJECT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8888/callback"
LOGIN_COMMAND = "uv run spotify-mcp-login"
REFRESH_MARGIN_S = 60


# --------------------------------------------------------------------------- settings
@dataclass(frozen=True)
class Settings:
    client_id: str
    redirect_uri: str
    token_path: Path


def load_settings() -> Settings:
    """Read settings from the environment, falling back to the project's ``.env``.

    Values already in the environment (e.g. from ``.mcp.json``'s ``env`` block) win.
    """
    load_dotenv(PROJECT_DIR / ".env", override=False)
    client_id = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
    if not client_id or client_id.startswith("<"):
        raise SpotifyError(
            ErrorCategory.CONFIG_ERROR,
            "SPOTIFY_CLIENT_ID is not set.",
            hint="Do not retry. Ask the user to set SPOTIFY_CLIENT_ID in the project's .env "
            "or in the env block of .mcp.json.",
        )
    redirect_uri = os.environ.get("SPOTIFY_REDIRECT_URI", "").strip() or DEFAULT_REDIRECT_URI
    token_path = Path(os.environ.get("SPOTIFY_TOKEN_PATH", "") or PROJECT_DIR / ".spotify_token.json")
    if not token_path.is_absolute():
        token_path = PROJECT_DIR / token_path
    return Settings(client_id=client_id, redirect_uri=redirect_uri, token_path=token_path)


# --------------------------------------------------------------------------- PKCE
def make_code_verifier() -> str:
    """43–128 chars from the unreserved set (RFC 7636 §4.1). token_urlsafe uses [A-Za-z0-9-_]."""
    return secrets.token_urlsafe(64)[:128]


def code_challenge_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_authorize_url(settings: Settings, challenge: str, state: str) -> str:
    params = {
        "client_id": settings.client_id,
        "response_type": "code",
        "redirect_uri": settings.redirect_uri,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "scope": " ".join(SCOPES),
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


# --------------------------------------------------------------------------- token store
@dataclass
class Token:
    access_token: str
    refresh_token: str
    expires_at: float
    scope: str = ""

    def expires_soon(self, now: float | None = None) -> bool:
        return (now if now is not None else time.time()) >= self.expires_at - REFRESH_MARGIN_S


def token_from_response(data: dict, previous_refresh_token: str | None = None) -> Token:
    """Build a Token from a /api/token response.

    Spotify may or may not rotate the refresh token. Keep the old one if no new one comes back.
    """
    refresh = data.get("refresh_token") or previous_refresh_token
    if not refresh:
        raise SpotifyError(ErrorCategory.AUTH_REQUIRED, "Token response had no refresh token.")
    return Token(
        access_token=data["access_token"],
        refresh_token=refresh,
        expires_at=time.time() + int(data.get("expires_in", 3600)),
        scope=data.get("scope", ""),
    )


def save_token(path: Path, token: Token) -> None:
    """Write atomically with mode 0600 so other users can't read the refresh token."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(token.__dict__, f)
    os.replace(tmp, path)


def load_token(path: Path) -> Token:
    try:
        data = json.loads(path.read_text())
        return Token(**data)
    except FileNotFoundError:
        raise SpotifyError(
            ErrorCategory.AUTH_REQUIRED,
            "No Spotify login found for this server.",
        ) from None
    except (ValueError, TypeError):
        raise SpotifyError(
            ErrorCategory.AUTH_REQUIRED,
            f"The stored Spotify token file ({path.name}) is corrupt.",
        ) from None


class TokenManager:
    """Hands out valid access tokens and refreshes them when needed (async)."""

    def __init__(self, settings: Settings, http: httpx.AsyncClient) -> None:
        self.settings = settings
        self._http = http
        self._token: Token | None = None

    async def get_access_token(self) -> str:
        if self._token is None:
            self._token = load_token(self.settings.token_path)
        if self._token.expires_soon():
            await self.refresh()
        return self._token.access_token

    async def refresh(self) -> None:
        if self._token is None:
            self._token = load_token(self.settings.token_path)
        try:
            resp = await self._http.post(
                TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": self._token.refresh_token,
                    "client_id": self.settings.client_id,
                },
            )
        except httpx.TransportError as exc:
            raise SpotifyError(
                ErrorCategory.UPSTREAM_UNAVAILABLE,
                f"Could not reach Spotify's token service ({type(exc).__name__}).",
            ) from None
        if resp.status_code >= 500:
            raise SpotifyError(
                ErrorCategory.UPSTREAM_UNAVAILABLE,
                "Spotify's token service returned a server error.",
                status=resp.status_code,
            )
        if resp.status_code != 200:
            # invalid_grant etc.: the refresh token was revoked or expired
            raise SpotifyError(
                ErrorCategory.AUTH_REQUIRED,
                "The stored Spotify login is no longer valid (refresh failed).",
                status=resp.status_code,
            )
        self._token = token_from_response(resp.json(), self._token.refresh_token)
        save_token(self.settings.token_path, self._token)


# --------------------------------------------------------------------------- login CLI
class _CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        expected_path = urlparse(self.server.redirect_uri).path or "/"  # type: ignore[attr-defined]
        parsed = urlparse(self.path)
        if parsed.path != expected_path:
            self.send_response(404)
            self.end_headers()
            return
        self.server.query = parse_qs(parsed.query)  # type: ignore[attr-defined]
        ok = "code" in self.server.query  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        msg = "Spotify login complete. You can close this tab." if ok else "Spotify login failed."
        self.wfile.write(f"<html><body><h3>{msg}</h3></body></html>".encode())

    def log_message(self, *args) -> None:  # silence default stderr logging
        pass


def wait_for_callback(redirect_uri: str, timeout_s: int = 180) -> dict[str, list[str]]:
    parsed = urlparse(redirect_uri)
    host, port = parsed.hostname or "127.0.0.1", parsed.port or 80
    server = HTTPServer((host, port), _CallbackHandler)
    server.redirect_uri = redirect_uri  # type: ignore[attr-defined]
    server.query = None  # type: ignore[attr-defined]
    server.timeout = 1
    deadline = time.monotonic() + timeout_s
    try:
        while server.query is None and time.monotonic() < deadline:  # type: ignore[attr-defined]
            server.handle_request()
    finally:
        server.server_close()
    if server.query is None:  # type: ignore[attr-defined]
        raise TimeoutError(f"No redirect to {redirect_uri} within {timeout_s}s.")
    return server.query  # type: ignore[attr-defined]


def exchange_code(settings: Settings, code: str, verifier: str) -> Token:
    resp = httpx.post(
        TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.redirect_uri,
            "client_id": settings.client_id,
            "code_verifier": verifier,
        },
        timeout=20,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Token exchange failed (HTTP {resp.status_code}): {resp.text[:300]}")
    return token_from_response(resp.json())


def check_login(settings: Settings) -> str:
    """Call GET /me with the stored token; return a short description of the user."""
    import asyncio

    async def _run() -> str:
        async with httpx.AsyncClient(timeout=20) as http:
            tm = TokenManager(settings, http)
            token = await tm.get_access_token()
            resp = await http.get(
                "https://api.spotify.com/v1/me", headers={"Authorization": f"Bearer {token}"}
            )
            if resp.status_code == 401:
                await tm.refresh()
                token = await tm.get_access_token()
                resp = await http.get(
                    "https://api.spotify.com/v1/me", headers={"Authorization": f"Bearer {token}"}
                )
            resp.raise_for_status()
            me = resp.json()
            return f"{me.get('display_name') or '(no display name)'} (user id: {me.get('id')})"

    return asyncio.run(_run())


def login_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="spotify-mcp-login",
        description="One-time Spotify login (OAuth PKCE) for the Spotify MCP server.",
    )
    parser.add_argument(
        "--check", action="store_true", help="Only verify the stored login by calling GET /me."
    )
    parser.add_argument("--no-browser", action="store_true", help="Print the URL, don't open it.")
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
        if args.check:
            print(f"Logged in as {check_login(settings)}. Token file: {settings.token_path}")
            return 0

        verifier = make_code_verifier()
        state = secrets.token_urlsafe(16)
        url = build_authorize_url(settings, code_challenge_s256(verifier), state)
        print("Open this URL to authorize the app (waiting up to 180s):\n")
        print(url, "\n", flush=True)
        if not args.no_browser:
            webbrowser.open(url)

        query = wait_for_callback(settings.redirect_uri)
        if query.get("state", [None])[0] != state:
            raise RuntimeError("State mismatch in OAuth callback; aborting (possible CSRF).")
        if "error" in query:
            raise RuntimeError(f"Authorization denied: {query['error'][0]}")
        token = exchange_code(settings, query["code"][0], verifier)
        save_token(settings.token_path, token)
        print(f"Saved token to {settings.token_path} (mode 0600).")
        print(f"Logged in as {check_login(settings)}.")
        return 0
    except SpotifyError as exc:
        print(exc.to_agent_message(), file=sys.stderr)
    except (RuntimeError, TimeoutError, OSError, httpx.HTTPError) as exc:
        print(f"Login failed: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(login_cli())
