"""Thin Google Calendar REST v3 helpers — plain httpx, no vendor SDK (ADR-0019 §4/§5).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to Google's fixed allowlist) and returns
plain dict/list projections of Google Calendar REST API v3 responses; nothing
vendor-typed escapes to callers (ADR-0004).

All requests target ``https://www.googleapis.com/calendar/v3/...``:

* ``GET /calendar/v3/calendars/primary`` — post-exchange identity & health probe;
* ``GET /calendar/v3/calendars/{calendarId}`` — calendar metadata;
* ``GET /calendar/v3/calendars/{calendarId}/acl`` — calendar ACL rules;
* ``GET /calendar/v3/calendars/{calendarId}/events`` — full & incremental
  (``syncToken``) event listing.

No user-supplied URL is ever dialled: every request target is built here from
validated calendar ids and provider pagination tokens, so a request leaving the
pinned host set is impossible by construction.
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Pinned Google Calendar API v3 base URL.
API_HOST_BASE = "https://www.googleapis.com"
CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"

# Bounded 429 handling: attempts and ceiling on a server-suggested wait.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Page size for Google Calendar events.list / acl.list pagination.
_PAGE_SIZE = 250

# Upper bound on paginated pages per API list call (defensive guard against an
# infinite nextPageToken loop).
_MAX_PAGINATION_PAGES = 200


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
    params: dict[str, str] | None = None,
) -> httpx.Response:
    """One guarded GET with bounded 429 backoff; typed errors, never vendor ones."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, params=params)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"google calendar api unreachable: {type(exc).__name__}",
                code="gcal_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("google calendar syncToken expired (HTTP 410)")
        if response.status_code >= 400:
            raise ConnectorError(
                f"google calendar api returned {response.status_code}",
                code="gcal_api_error",
            )
        return response
    raise ConnectorError(
        f"google calendar api returned {last_status}",
        code="gcal_rate_limited",
    )


async def _request_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    response = await _request(http, url, params=params)
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "google calendar api returned a non-JSON body",
            code="gcal_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "google calendar api returned an unexpected shape",
            code="gcal_api_error",
        )
    return payload


async def fetch_primary_calendar_email(http: httpx.AsyncClient) -> str | None:
    """Authenticated account email via ``GET /calendars/primary``, or ``None``."""
    payload = await _request_json(http, f"{CALENDAR_API_BASE}/calendars/primary")
    calendar_id = payload.get("id")
    if isinstance(calendar_id, str) and "@" in calendar_id:
        return calendar_id.strip()
    return None


async def get_calendar(http: httpx.AsyncClient, *, calendar_id: str) -> dict[str, Any]:
    """Fetch metadata for ``calendar_id`` (summary, timeZone, description)."""
    safe_id = quote(calendar_id, safe="")
    return await _request_json(http, f"{CALENDAR_API_BASE}/calendars/{safe_id}")


async def list_calendar_acl(http: httpx.AsyncClient, *, calendar_id: str) -> list[dict[str, Any]]:
    """Paginate all ACL rules on ``calendar_id``."""
    safe_id = quote(calendar_id, safe="")
    url = f"{CALENDAR_API_BASE}/calendars/{safe_id}/acl"
    items: list[dict[str, Any]] = []
    page_token: str | None = None
    for _ in range(_MAX_PAGINATION_PAGES):
        params: dict[str, str] = {"maxResults": str(_PAGE_SIZE)}
        if page_token is not None:
            params["pageToken"] = page_token
        payload = await _request_json(http, url, params=params)
        batch = payload.get("items")
        if isinstance(batch, list):
            items.extend(entry for entry in batch if isinstance(entry, dict))
        next_token = payload.get("nextPageToken")
        if not isinstance(next_token, str) or not next_token:
            return items
        page_token = next_token
    raise ConnectorError(
        "google calendar acl pagination exceeded safety limit",
        code="gcal_api_error",
    )


async def list_events_page(
    http: httpx.AsyncClient,
    *,
    calendar_id: str,
    page_token: str | None = None,
    sync_token: str | None = None,
    show_deleted: bool | None = None,
    max_results: int = _PAGE_SIZE,
) -> dict[str, Any]:
    """Fetch ONE page of ``events.list`` for ``calendar_id``."""
    safe_id = quote(calendar_id, safe="")
    url = f"{CALENDAR_API_BASE}/calendars/{safe_id}/events"
    params: dict[str, str] = {"maxResults": str(max_results)}
    if sync_token is not None:
        params["syncToken"] = sync_token
    elif show_deleted is not None:
        params["showDeleted"] = "true" if show_deleted else "false"
    if page_token is not None:
        params["pageToken"] = page_token
    return await _request_json(http, url, params=params)


async def list_all_events(
    http: httpx.AsyncClient,
    *,
    calendar_id: str,
) -> tuple[list[dict[str, Any]], str | None]:
    """Full-enumerate all live events in ``calendar_id`` and return ``nextSyncToken``."""
    events: list[dict[str, Any]] = []
    page_token: str | None = None
    for _ in range(_MAX_PAGINATION_PAGES):
        payload = await list_events_page(
            http,
            calendar_id=calendar_id,
            page_token=page_token,
            show_deleted=False,
        )
        batch = payload.get("items")
        if isinstance(batch, list):
            events.extend(entry for entry in batch if isinstance(entry, dict))
        next_token = payload.get("nextPageToken")
        if not isinstance(next_token, str) or not next_token:
            raw_sync = payload.get("nextSyncToken")
            sync_token = raw_sync if isinstance(raw_sync, str) and raw_sync else None
            return events, sync_token
        page_token = next_token
    raise ConnectorError(
        "google calendar events pagination exceeded safety limit",
        code="gcal_api_error",
    )


__all__ = (
    "API_HOST_BASE",
    "CALENDAR_API_BASE",
    "fetch_primary_calendar_email",
    "get_calendar",
    "list_all_events",
    "list_calendar_acl",
    "list_events_page",
)
