"""Status-code -> agent-facing error mapping."""

import httpx
import pytest

from spotify_mcp.errors import ErrorCategory, error_from_response


def _resp(status: int, body=None, headers=None) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers)


@pytest.mark.parametrize(
    ("status", "category", "retryable"),
    [
        (400, ErrorCategory.INVALID_INPUT, False),
        (401, ErrorCategory.AUTH_REQUIRED, False),
        (403, ErrorCategory.PERMISSION_DENIED, False),
        (404, ErrorCategory.NOT_FOUND, False),
        (429, ErrorCategory.RATE_LIMITED, True),
        (502, ErrorCategory.UPSTREAM_UNAVAILABLE, True),
    ],
)
def test_status_maps_to_category(status, category, retryable):
    err = error_from_response(_resp(status, {"error": {"status": status, "message": "x"}}))
    assert err.category is category
    assert err.retryable is retryable
    assert err.status == status


def test_not_found_message_names_resource_and_says_not_to_retry():
    err = error_from_response(
        _resp(404, {"error": {"status": 404, "message": "Resource not found"}}),
        resource="playlist '0000000000000000000000'",
    )
    msg = err.to_agent_message()
    assert msg.startswith("NOT_FOUND (HTTP 404): Playlist '0000000000000000000000' was not found")
    assert "Resource not found" in msg
    assert "Retryable: no" in msg
    assert "Do not retry with the same ID" in msg


def test_rate_limit_carries_retry_after():
    err = error_from_response(_resp(429, {"error": {"status": 429}}, {"Retry-After": "7"}))
    assert err.retry_after == 7
    assert "Retryable: yes (after 7s)" in err.to_agent_message()


def test_quota_exceeded_is_not_retryable():
    err = error_from_response(
        _resp(429, {"error": {"status": 429, "message": "quota", "reason": "QUOTA_EXCEEDED"}})
    )
    assert err.category is ErrorCategory.QUOTA_EXCEEDED
    assert not err.retryable


def test_non_json_error_body_is_handled():
    err = error_from_response(httpx.Response(503, text="<html>down</html>"))
    assert err.category is ErrorCategory.UPSTREAM_UNAVAILABLE


def test_with_hint_overrides_next_step():
    err = error_from_response(_resp(404)).with_hint("Call list_my_playlists.")
    assert err.to_agent_message().endswith("Next step: Call list_my_playlists.")
