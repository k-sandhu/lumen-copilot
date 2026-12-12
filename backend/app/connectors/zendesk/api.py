"""Thin Zendesk REST v2 helpers — plain httpx, no vendor SDK (ADR-0019 §4/§5).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to the connector's fixed allowlist) and
returns plain dict/list projections of Zendesk REST v2 responses; nothing
vendor-typed escapes to callers (ADR-0004).

All request URLs are constructed strictly from a validated Zendesk subdomain
label (``https://{subdomain}.zendesk.com/api/v2/...``) — server-supplied
pagination URLs (``after_url``, ``next_page``) are never dialled directly so a
request leaving the pinned host set is impossible by construction.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from typing import Any

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Valid single Zendesk subdomain label (RFC 1035/1123 label, lowercase ASCII).
SUBDOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

# Bounded 429 handling: attempts and ceiling on a server-suggested wait.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Cursor page size for cursor-paginated Zendesk v2 endpoints.
_PAGE_SIZE = 100

# Defensive pagination guard against runaway server loops.
_MAX_PAGINATION_PAGES = 200


def zendesk_host(subdomain: str) -> str:
    """Return the pinned ``<subdomain>.zendesk.com`` hostname after strict validation."""
    cleaned = subdomain.strip().casefold()
    if not SUBDOMAIN_RE.match(cleaned):
        raise ConnectorError(
            "invalid zendesk subdomain for API request",
            code="invalid_subdomain",
        )
    return f"{cleaned}.zendesk.com"


def _api_v2_base(subdomain: str) -> str:
    return f"https://{zendesk_host(subdomain)}/api/v2"


def _retry_after_seconds(response: httpx.Response) -> float:
    raw = response.headers.get("Retry-After", "1")
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 1.0
    return max(0.0, min(seconds, _MAX_RETRY_AFTER_SECONDS))


def _looks_like_cursor_error(response: httpx.Response) -> bool:
    """True when a 400/422 payload signals an expired or invalid Zendesk cursor."""
    if response.status_code not in {400, 422}:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, Mapping):
        return False
    text = f"{body.get('error', '')} {body.get('description', '')}".casefold()
    return "cursor" in text and any(
        token in text for token in ("expired", "invalid", "malformed", "too old")
    )


async def _request(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    treat_cursor_422_as_expired: bool = False,
) -> httpx.Response:
    """One guarded GET with bounded 429 backoff; typed errors, never vendor ones."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, params=params)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"zendesk api unreachable: {type(exc).__name__}",
                code="zendesk_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("zendesk sync cursor expired (HTTP 410)")
        if treat_cursor_422_as_expired and _looks_like_cursor_error(response):
            raise CursorExpiredError(f"zendesk sync cursor rejected (HTTP {response.status_code})")
        if response.status_code >= 400:
            raise ConnectorError(
                f"zendesk api returned {response.status_code}",
                code="zendesk_api_error",
            )
        return response
    raise ConnectorError(
        f"zendesk api returned {last_status}",
        code="zendesk_rate_limited",
    )


async def _request_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    treat_cursor_422_as_expired: bool = False,
) -> dict[str, Any]:
    response = await _request(
        http,
        url,
        params=params,
        treat_cursor_422_as_expired=treat_cursor_422_as_expired,
    )
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "zendesk api returned a non-JSON body",
            code="zendesk_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "zendesk api returned an unexpected shape",
            code="zendesk_api_error",
        )
    return payload


def _next_cursor_from_meta(payload: Mapping[str, Any]) -> str | None:
    """Extract the next cursor from Zendesk cursor-pagination ``meta``."""
    meta = payload.get("meta")
    if not isinstance(meta, Mapping):
        return None
    if meta.get("has_more") is not True:
        return None
    after = meta.get("after_cursor")
    return after if isinstance(after, str) and after else None


async def _paginate_cursor_collection(
    http: httpx.AsyncClient,
    url: str,
    *,
    collection_key: str,
    base_params: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Collect all items and any side-loaded ``users`` across cursor-paginated pages."""
    items: list[dict[str, Any]] = []
    users: list[dict[str, Any]] = []
    after_cursor: str | None = None
    seen_cursors: set[str] = set()

    for _ in range(_MAX_PAGINATION_PAGES):
        params: dict[str, str] = {"page[size]": str(_PAGE_SIZE)}
        if base_params:
            params.update(base_params)
        if after_cursor is not None:
            params["page[after]"] = after_cursor
        payload = await _request_json(http, url, params=params)
        batch = payload.get(collection_key)
        if isinstance(batch, list):
            items.extend(entry for entry in batch if isinstance(entry, dict))
        raw_users = payload.get("users")
        if isinstance(raw_users, list):
            users.extend(u for u in raw_users if isinstance(u, dict))

        next_cursor = _next_cursor_from_meta(payload)
        if next_cursor is None or next_cursor in seen_cursors:
            return items, users
        seen_cursors.add(next_cursor)
        after_cursor = next_cursor

    raise ConnectorError(
        "zendesk pagination exceeded safety limit",
        code="zendesk_api_error",
    )


async def fetch_me_email(http: httpx.AsyncClient, *, host: str) -> str | None:
    """Authenticated Zendesk account email via ``GET /api/v2/users/me.json``."""
    payload = await _request_json(http, f"https://{host}/api/v2/users/me.json")
    user = payload.get("user")
    if not isinstance(user, Mapping):
        return None
    email = user.get("email")
    return email if isinstance(email, str) and email else None


async def incremental_tickets_cursor_page(
    http: httpx.AsyncClient,
    *,
    subdomain: str,
    cursor: str | None = None,
    start_time: int | None = None,
) -> dict[str, Any]:
    """Fetch one page from Zendesk's cursor-based incremental tickets export."""
    params: dict[str, str] = {"include": "users,groups"}
    if cursor is not None:
        params["cursor"] = cursor
    else:
        params["start_time"] = str(0 if start_time is None else start_time)
    return await _request_json(
        http,
        f"{_api_v2_base(subdomain)}/incremental/tickets/cursor.json",
        params=params,
        treat_cursor_422_as_expired=cursor is not None,
    )


async def list_ticket_comments(
    http: httpx.AsyncClient, *, subdomain: str, ticket_id: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """List comments (public + internal) on ``ticket_id`` with side-loaded users."""
    return await _paginate_cursor_collection(
        http,
        f"{_api_v2_base(subdomain)}/tickets/{ticket_id}/comments.json",
        collection_key="comments",
        base_params={"include": "users"},
    )


async def list_deleted_tickets(http: httpx.AsyncClient, *, subdomain: str) -> list[dict[str, Any]]:
    """List soft-deleted tickets for deletion reconciliation."""
    items, _ = await _paginate_cursor_collection(
        http,
        f"{_api_v2_base(subdomain)}/deleted_tickets.json",
        collection_key="deleted_tickets",
    )
    return items


async def get_user(http: httpx.AsyncClient, *, subdomain: str, user_id: int) -> dict[str, Any]:
    """Fetch one Zendesk user record for ACL identity resolution."""
    payload = await _request_json(http, f"{_api_v2_base(subdomain)}/users/{user_id}.json")
    user = payload.get("user")
    if not isinstance(user, dict):
        raise ConnectorError(
            "zendesk user payload missing user object",
            code="zendesk_api_error",
        )
    return user


async def list_group_tickets(
    http: httpx.AsyncClient, *, subdomain: str, group_id: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """List tickets belonging to ``group_id`` (for group-ACL cascade re-exam)."""
    return await _paginate_cursor_collection(
        http,
        f"{_api_v2_base(subdomain)}/groups/{group_id}/tickets.json",
        collection_key="tickets",
        base_params={"include": "users"},
    )


async def incremental_articles_page(
    http: httpx.AsyncClient, *, subdomain: str, start_time: int
) -> dict[str, Any]:
    """Fetch one page from Zendesk Help Center incremental articles export."""
    return await _request_json(
        http,
        f"{_api_v2_base(subdomain)}/help_center/incremental/articles.json",
        params={"start_time": str(start_time)},
        treat_cursor_422_as_expired=True,
    )


async def get_user_segment(
    http: httpx.AsyncClient, *, subdomain: str, user_segment_id: int
) -> dict[str, Any]:
    """Fetch one Help Center user segment defining article visibility."""
    payload = await _request_json(
        http,
        f"{_api_v2_base(subdomain)}/help_center/user_segments/{user_segment_id}.json",
    )
    segment = payload.get("user_segment")
    if not isinstance(segment, dict):
        raise ConnectorError(
            "zendesk user_segment payload missing user_segment object",
            code="zendesk_api_error",
        )
    return segment


async def list_section_articles(
    http: httpx.AsyncClient, *, subdomain: str, section_id: int
) -> list[dict[str, Any]]:
    """List Help Center articles in ``section_id`` (for section-ACL cascades)."""
    items, _ = await _paginate_cursor_collection(
        http,
        f"{_api_v2_base(subdomain)}/help_center/sections/{section_id}/articles.json",
        collection_key="articles",
    )
    return items


__all__ = (
    "SUBDOMAIN_RE",
    "fetch_me_email",
    "get_user",
    "get_user_segment",
    "incremental_articles_page",
    "incremental_tickets_cursor_page",
    "list_deleted_tickets",
    "list_group_tickets",
    "list_section_articles",
    "list_ticket_comments",
    "zendesk_host",
)
