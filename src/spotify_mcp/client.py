"""Thin async wrapper around the Spotify Web API.

Responsibilities:
- attach a valid bearer token, and on 401 refresh once and retry;
- turn every failure (HTTP or network) into a categorized ``SpotifyError``;
- return parsed JSON. Tools do the trimming into compact output models.

There is deliberately no automatic retry on 429. The error carries
``retry_after`` and the agent decides, so a tool call never hangs silently.
"""

from __future__ import annotations

from typing import Any

import httpx

from .auth import Settings, TokenManager, load_settings
from .errors import ErrorCategory, SpotifyError, error_from_response

API_BASE = "https://api.spotify.com/v1"
DEFAULT_TIMEOUT = httpx.Timeout(15.0, connect=10.0)


class SpotifyClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None) -> None:
        self._http = http or httpx.AsyncClient(timeout=DEFAULT_TIMEOUT)
        self.tokens = TokenManager(settings, self._http)
        self._me: dict[str, Any] | None = None

    @classmethod
    def from_env(cls) -> SpotifyClient:
        return cls(load_settings())

    async def aclose(self) -> None:
        await self._http.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        resource: str | None = None,
    ) -> dict[str, Any]:
        """Call ``API_BASE + path``. ``resource`` describes the target for error messages."""
        response = await self._send(method, path, params=params, json=json)
        if response.status_code == 401:
            await self.tokens.refresh()
            response = await self._send(method, path, params=params, json=json)
        if response.status_code >= 400:
            raise error_from_response(response, resource)
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            raise SpotifyError(
                ErrorCategory.UPSTREAM_UNAVAILABLE,
                "Spotify returned a response that is not valid JSON.",
                status=response.status_code,
            ) from None

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        token = await self.tokens.get_access_token()
        try:
            return await self._http.request(
                method,
                f"{API_BASE}{path}",
                headers={"Authorization": f"Bearer {token}"},
                **kwargs,
            )
        except httpx.TimeoutException:
            raise SpotifyError(
                ErrorCategory.UPSTREAM_UNAVAILABLE, "The request to Spotify timed out."
            ) from None
        except httpx.TransportError as exc:
            raise SpotifyError(
                ErrorCategory.UPSTREAM_UNAVAILABLE,
                f"Could not reach Spotify ({type(exc).__name__}).",
            ) from None

    async def me(self) -> dict[str, Any]:
        """GET /me, cached for the server's lifetime (used to work out playlist edit rights)."""
        if self._me is None:
            self._me = await self.request("GET", "/me", resource="the current user profile")
        return self._me
