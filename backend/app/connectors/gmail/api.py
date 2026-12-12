"""Thin Gmail REST API v1 helpers — plain httpx, no Google SDK (ADR-0019 §4/§5).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to the connector's fixed allowlist) and
returns plain dict/bytes projections of Gmail REST v1 responses; nothing
vendor-typed escapes to callers (ADR-0004).

All requests target ``https://gmail.googleapis.com/gmail/v1/users/me/...``:

* ``GET /profile`` — authenticated mailbox email (post-exchange identity &
  health probe) and baseline ``historyId``;
* ``GET /threads`` — paginated thread listing with optional ``labelIds``,
  search query ``q``, and ``includeSpamTrash``;
* ``GET /threads/{id}?format=full`` — full thread messages, headers, MIME
  parts, and attachment descriptors (HTTP 404 → ``None`` for deleted threads);
* ``GET /history`` — incremental ``historyId`` replay (HTTP 404/410 →
  :class:`~app.connectors.base.CursorExpiredError`);
* ``GET /messages/{messageId}/attachments/{attachmentId}`` — bounded, streamed
  attachment download under ``max_bytes``.

No user-supplied URL is ever dialled: every URL is built here from pinned host
constants and URL-encoded Gmail resource ids, so egress outside the pinned host
set is impossible by construction.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Pinned Gmail REST API v1 base (host: gmail.googleapis.com).
API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"

# Bounded 429 handling: attempts and ceiling on a server-suggested wait.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Page size for threads.list and history.list.
_PAGE_SIZE = 100

# Upper bound on paginated pages per single API list call (defensive guard
# against a misbehaving server looping pagination forever).
_MAX_PAGINATION_PAGES = 200

# Stream chunk size for bounded attachment downloads.
_STREAM_CHUNK_BYTES = 64 * 1024

# JSON envelope overhead allowance on top of base64url-encoded attachment bytes.
_ATTACHMENT_JSON_OVERHEAD_BYTES = 4096

# History types requested from Gmail history.list.
_HISTORY_TYPES = ("messageAdded", "messageDeleted", "labelAdded", "labelRemoved")


def _retry_after_seconds(response: httpx.Response) -> float:
    raw = response.headers.get("Retry-After", "1")
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 1.0
    return max(0.0, min(seconds, _MAX_RETRY_AFTER_SECONDS))


async def _request(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | tuple[tuple[str, str], ...] | None = None,
    not_found_as_cursor_expired: bool = False,
    not_found_returns_none: bool = False,
) -> httpx.Response | None:
    """One guarded GET with bounded 429 backoff; typed errors, never vendor ones."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, params=params)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"gmail api unreachable: {type(exc).__name__}",
                code="gmail_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 404:
            if not_found_as_cursor_expired:
                raise CursorExpiredError("gmail historyId expired (HTTP 404)")
            if not_found_returns_none:
                return None
        if response.status_code == 410 and not_found_as_cursor_expired:
            raise CursorExpiredError("gmail historyId expired (HTTP 410)")
        if response.status_code >= 400:
            raise ConnectorError(
                f"gmail api returned {response.status_code}",
                code="gmail_api_error",
            )
        return response
    raise ConnectorError(
        f"gmail api returned {last_status}",
        code="gmail_rate_limited",
    )


def _decode_json_object(raw_bytes: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw_bytes)
    except ValueError as exc:
        raise ConnectorError(
            "gmail api returned a non-JSON body",
            code="gmail_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "gmail api returned an unexpected shape",
            code="gmail_api_error",
        )
    return payload


async def _request_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | tuple[tuple[str, str], ...] | None = None,
    not_found_as_cursor_expired: bool = False,
    not_found_returns_none: bool = False,
) -> dict[str, Any] | None:
    response = await _request(
        http,
        url,
        params=params,
        not_found_as_cursor_expired=not_found_as_cursor_expired,
        not_found_returns_none=not_found_returns_none,
    )
    if response is None:
        return None
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "gmail api returned a non-JSON body",
            code="gmail_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "gmail api returned an unexpected shape",
            code="gmail_api_error",
        )
    return payload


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


async def _stream_capped_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    max_body_bytes: int,
) -> dict[str, Any] | None:
    """Stream one guarded JSON GET under ``max_body_bytes``; ``None`` = over cap or 404."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            async with http.stream("GET", url) as response:
                if response.status_code == 429:
                    last_status = 429
                    if attempt < _MAX_ATTEMPTS - 1:
                        await asyncio.sleep(_retry_after_seconds(response))
                    continue
                if response.status_code == 404:
                    return None
                if response.status_code >= 400:
                    raise ConnectorError(
                        f"gmail api returned {response.status_code}",
                        code="gmail_api_error",
                    )
                if _declared_over_cap(response, max_body_bytes):
                    return None
                buffer = bytearray()
                step = min(_STREAM_CHUNK_BYTES, max_body_bytes + 1)
                async for chunk in response.aiter_bytes(chunk_size=step):
                    if _append_capped(buffer, chunk, max_body_bytes):
                        return None
                return _decode_json_object(bytes(buffer))
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"gmail api unreachable: {type(exc).__name__}",
                code="gmail_unreachable",
            ) from exc
    raise ConnectorError(
        f"gmail api returned {last_status}",
        code="gmail_rate_limited",
    )


def decode_base64url(data: str) -> bytes:
    """Decode Gmail base64url body/attachment payloads, normalizing missing padding."""
    stripped = data.strip()
    if not stripped:
        return b""
    padded = stripped + "=" * (-len(stripped) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, binascii.Error) as exc:
        raise ConnectorError(
            "gmail api returned malformed base64url payload",
            code="gmail_api_error",
        ) from exc


async def get_profile(http: httpx.AsyncClient) -> dict[str, Any]:
    """Fetch ``GET /users/me/profile`` (emailAddress + current historyId)."""
    payload = await _request_json(http, f"{API_BASE}/profile")
    assert payload is not None  # not_found_returns_none is False
    return payload


async def fetch_profile_email(http: httpx.AsyncClient) -> str | None:
    """Authenticated Gmail account email via ``users.getProfile``, or ``None``."""
    payload = await get_profile(http)
    email = payload.get("emailAddress")
    return email.strip() if isinstance(email, str) and email.strip() else None


async def list_threads(
    http: httpx.AsyncClient,
    *,
    label_ids: tuple[str, ...] = (),
    query: str | None = None,
    include_spam_trash: bool = False,
    max_threads: int | None = None,
) -> list[dict[str, Any]]:
    """Paginate ``GET /users/me/threads`` matching configured label/query filters."""
    threads: list[dict[str, Any]] = []
    page_token: str | None = None
    for _ in range(_MAX_PAGINATION_PAGES):
        page_limit = _PAGE_SIZE
        if max_threads is not None:
            remaining = max_threads - len(threads)
            if remaining <= 0:
                return threads
            page_limit = min(_PAGE_SIZE, remaining)

        params: list[tuple[str, str]] = [("maxResults", str(page_limit))]
        for label_id in label_ids:
            params.append(("labelIds", label_id))
        if query:
            params.append(("q", query))
        if include_spam_trash:
            params.append(("includeSpamTrash", "true"))
        if page_token is not None:
            params.append(("pageToken", page_token))

        payload = await _request_json(http, f"{API_BASE}/threads", params=tuple(params))
        assert payload is not None
        batch = payload.get("threads")
        if isinstance(batch, list):
            for entry in batch:
                if isinstance(entry, dict):
                    threads.append(entry)
                    if max_threads is not None and len(threads) >= max_threads:
                        return threads
        next_token = payload.get("nextPageToken")
        if not isinstance(next_token, str) or not next_token:
            return threads
        page_token = next_token

    raise ConnectorError(
        "gmail thread pagination exceeded safety limit",
        code="gmail_api_error",
    )


async def get_thread(http: httpx.AsyncClient, *, thread_id: str) -> dict[str, Any] | None:
    """Fetch ``GET /users/me/threads/{thread_id}?format=full``; ``None`` on 404."""
    safe_id = quote(thread_id, safe="")
    return await _request_json(
        http,
        f"{API_BASE}/threads/{safe_id}",
        params={"format": "full"},
        not_found_returns_none=True,
    )


async def list_history_page(
    http: httpx.AsyncClient,
    *,
    start_history_id: str,
    page_token: str | None = None,
    label_id: str | None = None,
) -> dict[str, Any]:
    """Fetch one page of ``GET /users/me/history`` (HTTP 404 → CursorExpiredError)."""
    params: list[tuple[str, str]] = [
        ("startHistoryId", start_history_id),
        ("maxResults", str(_PAGE_SIZE)),
    ]
    for htype in _HISTORY_TYPES:
        params.append(("historyTypes", htype))
    if label_id is not None:
        params.append(("labelId", label_id))
    if page_token is not None:
        params.append(("pageToken", page_token))

    payload = await _request_json(
        http,
        f"{API_BASE}/history",
        params=tuple(params),
        not_found_as_cursor_expired=True,
    )
    assert payload is not None
    return payload


async def get_attachment(
    http: httpx.AsyncClient,
    *,
    message_id: str,
    attachment_id: str,
    max_bytes: int,
) -> bytes | None:
    """Fetch and decode one Gmail attachment under ``max_bytes``; ``None`` if over cap/404."""
    safe_msg = quote(message_id, safe="")
    safe_att = quote(attachment_id, safe="")
    max_json_bytes = (max_bytes * 4) // 3 + _ATTACHMENT_JSON_OVERHEAD_BYTES
    payload = await _stream_capped_json(
        http,
        f"{API_BASE}/messages/{safe_msg}/attachments/{safe_att}",
        max_body_bytes=max_json_bytes,
    )
    if payload is None:
        return None
    declared_size = payload.get("size")
    if isinstance(declared_size, int) and declared_size > max_bytes:
        return None
    raw_data = payload.get("data")
    if not isinstance(raw_data, str) or not raw_data:
        return None
    decoded = decode_base64url(raw_data)
    if len(decoded) > max_bytes:
        return None
    return decoded


__all__ = (
    "API_BASE",
    "decode_base64url",
    "fetch_profile_email",
    "get_attachment",
    "get_profile",
    "get_thread",
    "list_history_page",
    "list_threads",
)
