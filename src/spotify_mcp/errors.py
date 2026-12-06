"""Error model shared by the HTTP client and the MCP tools.

Every failure is reduced to a small set of categories. Each one tells the agent
two things it cannot infer from a bare status code: whether retrying the *same*
call can help, and what to do instead. Tools turn a ``SpotifyError`` into a
``ToolError`` whose text is ``SpotifyError.to_agent_message()``.
"""

from __future__ import annotations

from enum import StrEnum

import httpx


class ErrorCategory(StrEnum):
    INVALID_INPUT = "INVALID_INPUT"  # 400: the request itself is wrong
    AUTH_REQUIRED = "AUTH_REQUIRED"  # 401 after refresh / no token: user must log in
    CONFIG_ERROR = "CONFIG_ERROR"  # server misconfigured (e.g. missing client id)
    PERMISSION_DENIED = "PERMISSION_DENIED"  # 403: not owner/collaborator or missing scope
    NOT_FOUND = "NOT_FOUND"  # 404: ID does not exist or is not visible
    RATE_LIMITED = "RATE_LIMITED"  # 429: short-term limit, retry after a delay
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"  # 429 + reason QUOTA_EXCEEDED: dev-mode quota used up
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"  # 5xx / network: transient


_DEFAULT_HINTS: dict[ErrorCategory, str] = {
    ErrorCategory.INVALID_INPUT: "Change the input; repeating the same call will fail again.",
    ErrorCategory.AUTH_REQUIRED: (
        "Do not retry. Ask the user to run `uv run spotify-mcp-login` in the spotify-mcp project directory "
        "and then try again."
    ),
    ErrorCategory.CONFIG_ERROR: "Do not retry. Ask the user to fix the server configuration.",
    ErrorCategory.PERMISSION_DENIED: (
        "Do not retry with the same input. The user may not own or collaborate on this "
        "resource, or the login lacks a scope."
    ),
    ErrorCategory.NOT_FOUND: (
        "Do not retry with the same ID. Get a valid ID from the tool that lists or searches "
        "this kind of resource."
    ),
    ErrorCategory.RATE_LIMITED: "Wait, then retry the same call once.",
    ErrorCategory.QUOTA_EXCEEDED: (
        "Do not retry now; the Spotify app's request quota is used up. Tell the user."
    ),
    ErrorCategory.UPSTREAM_UNAVAILABLE: "Temporary problem on Spotify's side; retry once shortly.",
}

_RETRYABLE = {ErrorCategory.RATE_LIMITED, ErrorCategory.UPSTREAM_UNAVAILABLE}


class SpotifyError(Exception):
    def __init__(
        self,
        category: ErrorCategory,
        message: str,
        *,
        hint: str | None = None,
        retry_after: int | None = None,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.message = message
        self.hint = hint or _DEFAULT_HINTS[category]
        self.retry_after = retry_after
        self.status = status

    @property
    def retryable(self) -> bool:
        return self.category in _RETRYABLE

    def with_hint(self, hint: str) -> SpotifyError:
        """Return a copy with a tool-specific next step (e.g. which tool supplies valid IDs)."""
        return SpotifyError(
            self.category,
            self.message,
            hint=hint,
            retry_after=self.retry_after,
            status=self.status,
        )

    def to_agent_message(self) -> str:
        retry = "yes" if self.retryable else "no"
        if self.retry_after is not None:
            retry += f" (after {self.retry_after}s)"
        status = f" (HTTP {self.status})" if self.status else ""
        return f"{self.category}{status}: {self.message} Retryable: {retry}. Next step: {self.hint}"

    def __str__(self) -> str:  # pragma: no cover - convenience
        return self.to_agent_message()


def _spotify_error_body(response: httpx.Response) -> tuple[str | None, str | None]:
    """Extract (message, reason) from Spotify's ``{"error": {...}}`` body, if present."""
    try:
        body = response.json()
    except ValueError:
        return None, None
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        return err.get("message"), err.get("reason")
    if isinstance(err, str):  # accounts service style: {"error": "...", "error_description": "..."}
        return body.get("error_description") or err, None
    return None, None


def error_from_response(response: httpx.Response, resource: str | None = None) -> SpotifyError:
    """Map a non-2xx Spotify response to a categorized ``SpotifyError``.

    ``resource`` is a short human description such as ``"playlist '37i9…'"`` used to
    make the message specific.
    """
    status = response.status_code
    api_msg, reason = _spotify_error_body(response)
    what = resource or "the requested resource"
    detail = f" Spotify said: {api_msg!r}." if api_msg else ""

    if status == 400:
        return SpotifyError(
            ErrorCategory.INVALID_INPUT,
            f"Spotify rejected the request for {what}.{detail}",
            status=status,
        )
    if status == 401:
        return SpotifyError(
            ErrorCategory.AUTH_REQUIRED,
            f"Spotify did not accept the access token.{detail}",
            status=status,
        )
    if status == 403:
        return SpotifyError(
            ErrorCategory.PERMISSION_DENIED,
            f"Not allowed to access {what}.{detail}",
            status=status,
        )
    if status == 404:
        return SpotifyError(
            ErrorCategory.NOT_FOUND,
            f"{what[:1].upper()}{what[1:]} was not found or is not visible to this user.{detail}",
            status=status,
        )
    if status == 429:
        retry_after = _parse_retry_after(response)
        if reason == "QUOTA_EXCEEDED":
            return SpotifyError(
                ErrorCategory.QUOTA_EXCEEDED,
                "The Spotify app's Development Mode request quota is exhausted.",
                status=status,
                retry_after=retry_after,
            )
        return SpotifyError(
            ErrorCategory.RATE_LIMITED,
            "Spotify rate limit reached.",
            status=status,
            retry_after=retry_after,
        )
    if status >= 500:
        return SpotifyError(
            ErrorCategory.UPSTREAM_UNAVAILABLE,
            f"Spotify returned a server error.{detail}",
            status=status,
        )
    return SpotifyError(
        ErrorCategory.INVALID_INPUT,
        f"Unexpected Spotify response for {what}.{detail}",
        status=status,
    )


def _parse_retry_after(response: httpx.Response) -> int | None:
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        return max(0, int(value))
    except ValueError:
        return None
