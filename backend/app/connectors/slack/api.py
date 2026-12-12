"""Thin Slack Web API helpers — plain httpx, no Slack SDK (ADR-0004 / ADR-0019).

Every function takes the framework-supplied guarded client (``run.http`` —
already authenticated, host-pinned to ``slack.com`` / ``api.slack.com`` /
``files.slack.com``) and returns plain dict/list/bytes projections of Slack's
REST responses; nothing vendor-typed escapes to callers outside this package.

Fault posture:

* **HTTP 429 / Retry-After** (or Slack ``ok=false, error=ratelimited``) —
  bounded backoff (never in the request path; connectors run inside Celery);
* **streamed downloads under a hard byte cap** — attachment downloads validate
  ``https://files.slack.com/...`` before requesting and stop reading at
  ``max_bytes + 1`` bytes so a missing or inaccurate declared size cannot
  exhaust worker memory;
* **cursor errors** (``invalid_cursor`` / ``cursor_expired``) — raised as the
  typed :class:`~app.connectors.base.CursorExpiredError` so the framework
  clears the cursor and falls back to a full resync;
* **every other fault** — raised as a typed, vendor-free
  :class:`~app.connectors.base.ConnectorError` with a stable ``code`` (never
  leaking tokens or raw vendor error bodies).
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

API_BASE = "https://api.slack.com/api"
_FILES_HOST = "files.slack.com"

_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0
_PAGE_SIZE = 200
_STREAM_CHUNK_BYTES = 64 * 1024

_CURSOR_ERRORS = frozenset({"invalid_cursor", "cursor_expired"})
_AUTH_ERRORS = frozenset(
    {"invalid_auth", "token_revoked", "token_expired", "account_inactive", "not_authed"}
)
_INACCESSIBLE_CHANNEL_ERRORS = frozenset({"channel_not_found", "not_in_channel", "is_archived"})


def _retry_after_seconds(response: httpx.Response) -> float:
    raw = response.headers.get("Retry-After", "1")
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 1.0
    return max(0.0, min(seconds, _MAX_RETRY_AFTER_SECONDS))


async def _api_get(
    http: httpx.AsyncClient,
    method: str,
    *,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    """One guarded Slack Web API GET with bounded 429 backoff and typed errors."""
    url = f"{API_BASE}/{method}"
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, params=params)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"slack api unreachable: {type(exc).__name__}", code="slack_unreachable"
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code >= 400:
            raise ConnectorError(
                f"slack api returned {response.status_code}", code="slack_api_error"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise ConnectorError(
                "slack api returned a non-JSON body", code="slack_api_error"
            ) from exc
        if not isinstance(payload, dict):
            raise ConnectorError("slack api returned an unexpected shape", code="slack_api_error")

        if payload.get("ok") is True:
            return payload

        err = payload.get("error")
        err_str = err if isinstance(err, str) else ""
        if err_str == "ratelimited":
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if err_str in _CURSOR_ERRORS:
            raise CursorExpiredError("slack pagination or sync cursor expired")
        if err_str in _AUTH_ERRORS:
            raise ConnectorError("slack authentication failed", code="slack_auth_error")
        if err_str in _INACCESSIBLE_CHANNEL_ERRORS:
            raise ConnectorError(
                "slack channel is inaccessible or removed", code="slack_channel_inaccessible"
            )
        raise ConnectorError("slack api returned an error response", code="slack_api_error")

    raise ConnectorError(f"slack api rate limited ({last_status})", code="slack_rate_limited")


def _next_cursor(payload: dict[str, Any]) -> str | None:
    meta = payload.get("response_metadata")
    if not isinstance(meta, dict):
        return None
    cursor = meta.get("next_cursor")
    return cursor if isinstance(cursor, str) and cursor else None


async def auth_test(http: httpx.AsyncClient) -> dict[str, Any]:
    """Validate the Slack token and obtain workspace identity (``auth.test``)."""
    return await _api_get(http, "auth.test")


async def get_user_info(http: httpx.AsyncClient, user_id: str) -> dict[str, Any]:
    """Fetch one Slack user's profile and status (``users.info``)."""
    payload = await _api_get(http, "users.info", params={"user": user_id})
    user = payload.get("user")
    if not isinstance(user, dict):
        raise ConnectorError("slack users.info returned no user object", code="slack_api_error")
    return user


async def fetch_account_email(http: httpx.AsyncClient) -> str | None:
    """The authenticated Slack account's email via ``auth.test`` + ``users.info``."""
    identity = await auth_test(http)
    user_id = identity.get("user_id")
    if not isinstance(user_id, str) or not user_id:
        return None
    user = await get_user_info(http, user_id)
    profile = user.get("profile")
    if not isinstance(profile, dict):
        return None
    email = profile.get("email")
    return email if isinstance(email, str) and email else None


async def list_channels(
    http: httpx.AsyncClient,
    *,
    types: str,
    exclude_archived: bool = False,
) -> list[dict[str, Any]]:
    """List authorized Slack channels (paginated ``conversations.list``)."""
    channels: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        params: dict[str, str] = {
            "types": types,
            "exclude_archived": "true" if exclude_archived else "false",
            "limit": str(_PAGE_SIZE),
        }
        if cursor is not None:
            params["cursor"] = cursor
        payload = await _api_get(http, "conversations.list", params=params)
        batch = payload.get("channels")
        if isinstance(batch, list):
            channels.extend(entry for entry in batch if isinstance(entry, dict))
        cursor = _next_cursor(payload)
        if cursor is None:
            return channels


async def get_channel_info(http: httpx.AsyncClient, channel_id: str) -> dict[str, Any]:
    """Fetch one channel's metadata (``conversations.info``)."""
    payload = await _api_get(http, "conversations.info", params={"channel": channel_id})
    channel = payload.get("channel")
    if not isinstance(channel, dict):
        raise ConnectorError(
            "slack conversations.info returned no channel object", code="slack_api_error"
        )
    return channel


async def list_channel_members(http: httpx.AsyncClient, channel_id: str) -> list[str]:
    """List member user IDs of a channel (paginated ``conversations.members``)."""
    members: list[str] = []
    cursor: str | None = None
    while True:
        params: dict[str, str] = {
            "channel": channel_id,
            "limit": str(_PAGE_SIZE),
        }
        if cursor is not None:
            params["cursor"] = cursor
        payload = await _api_get(http, "conversations.members", params=params)
        batch = payload.get("members")
        if isinstance(batch, list):
            members.extend(uid for uid in batch if isinstance(uid, str) and uid)
        cursor = _next_cursor(payload)
        if cursor is None:
            return members


async def get_channel_history(
    http: httpx.AsyncClient,
    channel_id: str,
    *,
    oldest: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch top-level messages in a channel (paginated ``conversations.history``).

    Returns ``(messages, complete)`` where ``complete`` is ``False`` if Slack
    reported ``has_more=true`` without a continuation ``next_cursor`` (a
    truncated page whose completeness cannot be proven).
    """
    messages: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        params: dict[str, str] = {
            "channel": channel_id,
            "limit": str(_PAGE_SIZE),
        }
        if oldest is not None and oldest != "0":
            params["oldest"] = oldest
            params["inclusive"] = "false"
        if cursor is not None:
            params["cursor"] = cursor
        payload = await _api_get(http, "conversations.history", params=params)
        batch = payload.get("messages")
        if isinstance(batch, list):
            messages.extend(msg for msg in batch if isinstance(msg, dict))
        cursor = _next_cursor(payload)
        if cursor is None:
            truncated = payload.get("has_more") is True
            return messages, not truncated


async def get_thread_replies(
    http: httpx.AsyncClient,
    channel_id: str,
    thread_ts: str,
) -> list[dict[str, Any]]:
    """Fetch all messages in a thread (paginated ``conversations.replies``)."""
    messages: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        params: dict[str, str] = {
            "channel": channel_id,
            "ts": thread_ts,
            "limit": str(_PAGE_SIZE),
        }
        if cursor is not None:
            params["cursor"] = cursor
        payload = await _api_get(http, "conversations.replies", params=params)
        batch = payload.get("messages")
        if isinstance(batch, list):
            messages.extend(msg for msg in batch if isinstance(msg, dict))
        cursor = _next_cursor(payload)
        if cursor is None:
            return messages


def _is_allowed_file_url(url: str) -> bool:
    """True iff ``url`` is an https URL targeting ``files.slack.com`` with no userinfo."""
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and "@" not in parts.netloc
        and (parts.hostname or "").casefold() == _FILES_HOST
        and parts.port is None
    )


def _append_capped(buffer: bytearray, chunk: bytes, max_bytes: int) -> bool:
    """Append at most ``max_bytes + 1 - len(buffer)`` bytes; ``True`` = over cap."""
    room = max_bytes + 1 - len(buffer)
    if room > 0:
        buffer.extend(chunk[:room])
    return len(buffer) > max_bytes


def _declared_over_cap(response: httpx.Response, max_bytes: int) -> bool:
    raw = response.headers.get("Content-Length")
    if raw is None:
        return False
    try:
        return int(raw) > max_bytes
    except ValueError:
        return False


async def download_file(
    http: httpx.AsyncClient,
    url_private_download: str,
    *,
    max_bytes: int,
) -> bytes | None:
    """Stream one Slack attachment from ``files.slack.com`` under ``max_bytes``.

    Returns ``None`` when the URL is off-allowlist or the payload exceeds the
    byte cap so the caller skips and counts the file rather than buffering
    unbounded memory or dialling an unpinned host.
    """
    if not _is_allowed_file_url(url_private_download):
        return None
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            async with http.stream("GET", url_private_download) as response:
                if response.status_code == 429:
                    last_status = 429
                    if attempt < _MAX_ATTEMPTS - 1:
                        await asyncio.sleep(_retry_after_seconds(response))
                    continue
                if response.status_code >= 400:
                    raise ConnectorError(
                        f"slack file download returned {response.status_code}",
                        code="slack_api_error",
                    )
                if _declared_over_cap(response, max_bytes):
                    return None
                buffer = bytearray()
                step = min(_STREAM_CHUNK_BYTES, max_bytes + 1)
                async for chunk in response.aiter_bytes(chunk_size=step):
                    if _append_capped(buffer, chunk, max_bytes):
                        return None
                return bytes(buffer)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"slack file host unreachable: {type(exc).__name__}", code="slack_unreachable"
            ) from exc
    raise ConnectorError(
        f"slack file download rate limited ({last_status})", code="slack_rate_limited"
    )


__all__ = (
    "API_BASE",
    "auth_test",
    "download_file",
    "fetch_account_email",
    "get_channel_history",
    "get_channel_info",
    "get_thread_replies",
    "get_user_info",
    "list_channel_members",
    "list_channels",
)
