"""Thin Microsoft Graph v1.0 Outlook Mail & Calendar REST helpers (ADR-0019 §4/§5).

Plain ``httpx``, zero vendor SDKs, strictly **read-only GET** requests over the
framework-supplied guarded, authenticated client (``run.http`` or delegated
session client — host-pinned to ``graph.microsoft.com``). Nothing vendor-typed
escapes to callers (ADR-0004).

All requests target ``https://graph.microsoft.com/v1.0/me/...``:

* ``GET /v1.0/me`` — post-exchange identity, mailbox time zone & health probe;
* ``GET /v1.0/me/mailFolders`` — delegated mail folder enumeration;
* ``GET /v1.0/me/messages/delta`` &
  ``GET /v1.0/me/mailFolders/{folderId}/messages/delta`` — initial & incremental
  message delta sync with tombstones (``@removed``);
* ``GET /v1.0/me/messages`` & ``GET /v1.0/me/messages/{id}`` — live search and
  thread reading for delegated conversational tools;
* ``GET /v1.0/me/messages/{id}/attachments`` — **metadata-only** attachment
  listing (never downloads attachment bytes);
* ``GET /v1.0/me/calendars`` — delegated calendar enumeration;
* ``GET /v1.0/me/calendarView/delta`` &
  ``GET /v1.0/me/calendars/{calendarId}/calendarView/delta`` — initial &
  incremental calendar event delta sync with tombstones;
* ``GET /v1.0/me/calendarView`` &
  ``GET /v1.0/me/calendars/{calendarId}/calendarView`` — live calendar window
  queries in the user's requested time zone.

No user-supplied URL is ever dialled: every request target is constructed from
validated identifiers, and every Graph ``@odata.nextLink`` / ``@odata.deltaLink``
is validated against the pinned ``https://graph.microsoft.com/v1.0/`` prefix
before dialling (SSRF guard).
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Pinned Microsoft Graph v1.0 host & base URL.
GRAPH_HOST = "graph.microsoft.com"
GRAPH_API_BASE = "https://graph.microsoft.com/v1.0"

# Bounded 429 handling: attempts and ceiling on a server-suggested wait.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Default page size for Graph collection & delta requests.
_PAGE_LIMIT = 50

# Defensive ceiling on paginated pages per single API list call.
_MAX_PAGINATION_PAGES = 200

# Graph error codes signalling an expired/invalid delta sync token (HTTP 400/410).
_EXPIRED_DELTA_CODES = frozenset(
    {
        "syncStateNotFound",
        "resyncRequired",
        "invalidDeltaToken",
        "ErrorInvalidSyncStateData",
        "SyncStateInvalid",
    }
)

# Read-only field selections — keep payloads bounded and omit raw attachment bytes.
_MESSAGE_SELECT = (
    "id,conversationId,subject,from,toRecipients,ccRecipients,"
    "receivedDateTime,lastModifiedDateTime,body,bodyPreview,hasAttachments,"
    "webLink,parentFolderId,isDraft"
)
_MESSAGE_SUMMARY_SELECT = (
    "id,conversationId,subject,from,toRecipients,ccRecipients,"
    "receivedDateTime,bodyPreview,hasAttachments,webLink,parentFolderId,isDraft"
)
_ATTACHMENT_META_SELECT = "id,name,contentType,size,isInline,lastModifiedDateTime"
_EVENT_SELECT = (
    "id,subject,start,end,location,organizer,attendees,isAllDay,isCancelled,"
    "sensitivity,showAs,body,bodyPreview,webLink,onlineMeetingUrl,lastModifiedDateTime"
)
_FOLDER_SELECT = "id,displayName,parentFolderId,totalItemCount,unreadItemCount,isHidden"
_CALENDAR_SELECT = "id,name,isDefaultCalendar,owner,canEdit"


def validate_graph_url(url: str, *, as_cursor: bool = False) -> str:
    """Validate that a Graph pagination/delta URL stays on pinned ``graph.microsoft.com``."""
    parsed = urlsplit(url)
    valid = (
        parsed.scheme == "https"
        and (parsed.hostname or "").casefold() == GRAPH_HOST
        and parsed.port is None
        and "@" not in parsed.netloc
        and parsed.path.startswith("/v1.0/")
    )
    if not valid:
        if as_cursor:
            raise CursorExpiredError("outlook delta cursor URL is outside pinned Graph host")
        raise ConnectorError(
            "outlook graph pagination link escaped pinned host",
            code="outlook_api_error",
        )
    return url


def _retry_after_seconds(response: httpx.Response) -> float:
    raw = response.headers.get("Retry-After", "1")
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 1.0
    return max(0.0, min(seconds, _MAX_RETRY_AFTER_SECONDS))


def _is_expired_delta_error(response: httpx.Response) -> bool:
    """True when Graph signals an expired delta sync state (HTTP 410 or 400 syncStateNotFound)."""
    if response.status_code == 410:
        return True
    if response.status_code != 400:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    error = payload.get("error")
    if not isinstance(error, dict):
        return False
    code = error.get("code")
    if isinstance(code, str) and code in _EXPIRED_DELTA_CODES:
        return True
    inner = error.get("innerError")
    if isinstance(inner, dict):
        inner_code = inner.get("code")
        if isinstance(inner_code, str) and inner_code in _EXPIRED_DELTA_CODES:
            return True
    return False


async def _request(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    allow_not_found: bool = False,
) -> httpx.Response | None:
    """One guarded read-only GET with bounded 429 backoff; typed errors only."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"outlook graph api unreachable: {type(exc).__name__}",
                code="outlook_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if _is_expired_delta_error(response):
            raise CursorExpiredError("outlook delta sync cursor expired")
        if allow_not_found and response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise ConnectorError(
                f"outlook graph api returned {response.status_code}",
                code="outlook_api_error",
            )
        return response
    raise ConnectorError(
        f"outlook graph api returned {last_status}",
        code="outlook_rate_limited",
    )


async def _request_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    response = await _request(http, url, params=params, headers=headers)
    assert response is not None  # allow_not_found is False
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "outlook graph api returned a non-JSON body",
            code="outlook_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "outlook graph api returned an unexpected shape",
            code="outlook_api_error",
        )
    return payload


async def _paginate_value(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    max_items: int | None = None,
) -> list[dict[str, Any]]:
    """Collect ``value`` entries across ``@odata.nextLink`` paginated Graph responses."""
    items: list[dict[str, Any]] = []
    next_url: str | None = url
    current_params = params
    for _ in range(_MAX_PAGINATION_PAGES):
        assert next_url is not None
        payload = await _request_json(http, next_url, params=current_params, headers=headers)
        current_params = None  # @odata.nextLink already encodes query parameters
        batch = payload.get("value")
        if isinstance(batch, list):
            for entry in batch:
                if isinstance(entry, dict):
                    items.append(entry)
                    if max_items is not None and len(items) >= max_items:
                        return items
        raw_next = payload.get("@odata.nextLink")
        if not isinstance(raw_next, str) or not raw_next:
            return items
        next_url = validate_graph_url(raw_next)
    raise ConnectorError(
        "outlook graph pagination exceeded safety limit",
        code="outlook_api_error",
    )


def _timezone_headers(timezone: str | None) -> dict[str, str] | None:
    if not timezone:
        return None
    cleaned = timezone.replace('"', "").replace("\r", "").replace("\n", "").strip()
    if not cleaned:
        return None
    return {"Prefer": f'outlook.timezone="{cleaned}"'}


async def fetch_me(http: httpx.AsyncClient) -> dict[str, Any]:
    """Fetch authenticated Microsoft Entra account profile via ``GET /v1.0/me``."""
    return await _request_json(
        http,
        f"{GRAPH_API_BASE}/me",
        params={"$select": "mail,userPrincipalName,displayName,mailboxSettings"},
    )


async def fetch_me_email(http: httpx.AsyncClient) -> str | None:
    """Authenticated Microsoft Entra account email via ``GET /v1.0/me``, or ``None``."""
    payload = await fetch_me(http)
    mail = payload.get("mail")
    if isinstance(mail, str) and mail.strip():
        return mail.strip()
    upn = payload.get("userPrincipalName")
    if isinstance(upn, str) and upn.strip():
        return upn.strip()
    return None


async def list_mail_folders(http: httpx.AsyncClient) -> list[dict[str, Any]]:
    """List delegated mail folders via ``GET /v1.0/me/mailFolders``."""
    return await _paginate_value(
        http,
        f"{GRAPH_API_BASE}/me/mailFolders",
        params={"$select": _FOLDER_SELECT, "$top": str(_PAGE_LIMIT)},
    )


async def list_messages_delta_page(
    http: httpx.AsyncClient,
    *,
    folder_id: str | None = None,
    delta_url: str | None = None,
    page_size: int = _PAGE_LIMIT,
) -> tuple[list[dict[str, Any]], str | None, str | None]:
    """Fetch ONE page of ``/me/messages/delta`` or ``/me/mailFolders/{id}/messages/delta``.

    Returns ``(items, next_link, delta_link)``. Every returned link is validated
    against the pinned ``graph.microsoft.com`` host.
    """
    if delta_url is not None:
        url = validate_graph_url(delta_url, as_cursor=True)
        payload = await _request_json(http, url)
    else:
        if folder_id:
            safe_folder = quote(folder_id, safe="")
            url = f"{GRAPH_API_BASE}/me/mailFolders/{safe_folder}/messages/delta"
        else:
            url = f"{GRAPH_API_BASE}/me/messages/delta"
        payload = await _request_json(
            http,
            url,
            params={"$top": str(page_size), "$select": _MESSAGE_SELECT},
        )

    raw_value = payload.get("value")
    items = (
        [entry for entry in raw_value if isinstance(entry, dict)]
        if isinstance(raw_value, list)
        else []
    )
    raw_next = payload.get("@odata.nextLink")
    next_link = validate_graph_url(raw_next) if isinstance(raw_next, str) and raw_next else None

    raw_delta = payload.get("@odata.deltaLink")
    delta_link = validate_graph_url(raw_delta) if isinstance(raw_delta, str) and raw_delta else None
    return items, next_link, delta_link


async def search_messages(
    http: httpx.AsyncClient,
    *,
    query: str | None = None,
    folder_id: str | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Search or list recent delegated Outlook messages (bounded, read-only)."""
    bounded_limit = max(1, min(limit, 50))
    if folder_id:
        safe_folder = quote(folder_id, safe="")
        url = f"{GRAPH_API_BASE}/me/mailFolders/{safe_folder}/messages"
    else:
        url = f"{GRAPH_API_BASE}/me/messages"

    params: dict[str, str] = {
        "$top": str(bounded_limit),
        "$select": _MESSAGE_SUMMARY_SELECT,
    }
    headers: dict[str, str] | None = None
    cleaned_query = (query or "").replace("\r", " ").replace("\n", " ").strip()
    if cleaned_query:
        escaped = cleaned_query.replace("\\", "\\\\").replace('"', '\\"')
        params["$search"] = f'"{escaped}"'
        headers = {"ConsistencyLevel": "eventual"}
    else:
        params["$orderby"] = "receivedDateTime desc"

    payload = await _request_json(http, url, params=params, headers=headers)
    raw_value = payload.get("value")
    if not isinstance(raw_value, list):
        return []
    return [entry for entry in raw_value if isinstance(entry, dict)][:bounded_limit]


async def get_message(http: httpx.AsyncClient, *, message_id: str) -> dict[str, Any] | None:
    """Fetch one delegated Outlook message by id; returns ``None`` on 404."""
    safe_id = quote(message_id, safe="")
    response = await _request(
        http,
        f"{GRAPH_API_BASE}/me/messages/{safe_id}",
        params={"$select": _MESSAGE_SELECT},
        allow_not_found=True,
    )
    if response is None:
        return None
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "outlook graph api returned a non-JSON body",
            code="outlook_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "outlook graph api returned an unexpected shape",
            code="outlook_api_error",
        )
    return payload


async def list_conversation_messages(
    http: httpx.AsyncClient,
    *,
    conversation_id: str,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Fetch bounded messages belonging to an Outlook ``conversationId``."""
    bounded_limit = max(1, min(limit, 50))
    escaped_conv = conversation_id.replace("'", "''")
    payload = await _request_json(
        http,
        f"{GRAPH_API_BASE}/me/messages",
        params={
            "$filter": f"conversationId eq '{escaped_conv}'",
            "$top": str(bounded_limit),
            "$select": _MESSAGE_SELECT,
        },
    )
    raw_value = payload.get("value")
    if not isinstance(raw_value, list):
        return []
    return [entry for entry in raw_value if isinstance(entry, dict)][:bounded_limit]


async def list_message_attachments(
    http: httpx.AsyncClient,
    *,
    message_id: str,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """List **metadata only** for a message's attachments (never downloads bytes)."""
    bounded_limit = max(1, min(limit, 50))
    safe_id = quote(message_id, safe="")
    payload = await _request_json(
        http,
        f"{GRAPH_API_BASE}/me/messages/{safe_id}/attachments",
        params={"$select": _ATTACHMENT_META_SELECT, "$top": str(bounded_limit)},
    )
    raw_value = payload.get("value")
    if not isinstance(raw_value, list):
        return []
    return [entry for entry in raw_value if isinstance(entry, dict)][:bounded_limit]


async def list_calendars(http: httpx.AsyncClient) -> list[dict[str, Any]]:
    """List delegated calendars via ``GET /v1.0/me/calendars``."""
    return await _paginate_value(
        http,
        f"{GRAPH_API_BASE}/me/calendars",
        params={"$select": _CALENDAR_SELECT, "$top": str(_PAGE_LIMIT)},
    )


async def list_calendar_view_delta_page(
    http: httpx.AsyncClient,
    *,
    start_datetime: str | None = None,
    end_datetime: str | None = None,
    calendar_id: str | None = None,
    delta_url: str | None = None,
    timezone: str | None = None,
    page_size: int = _PAGE_LIMIT,
) -> tuple[list[dict[str, Any]], str | None, str | None]:
    """Fetch ONE page of ``/me/calendarView/delta`` or ``/me/calendars/{id}/calendarView/delta``."""
    headers = _timezone_headers(timezone)
    if delta_url is not None:
        url = validate_graph_url(delta_url, as_cursor=True)
        payload = await _request_json(http, url, headers=headers)
    else:
        if calendar_id:
            safe_cal = quote(calendar_id, safe="")
            url = f"{GRAPH_API_BASE}/me/calendars/{safe_cal}/calendarView/delta"
        else:
            url = f"{GRAPH_API_BASE}/me/calendarView/delta"
        params: dict[str, str] = {
            "$top": str(page_size),
            "$select": _EVENT_SELECT,
        }
        if start_datetime:
            params["startDateTime"] = start_datetime
        if end_datetime:
            params["endDateTime"] = end_datetime
        payload = await _request_json(http, url, params=params, headers=headers)

    raw_value = payload.get("value")
    items = (
        [entry for entry in raw_value if isinstance(entry, dict)]
        if isinstance(raw_value, list)
        else []
    )
    raw_next = payload.get("@odata.nextLink")
    next_link = validate_graph_url(raw_next) if isinstance(raw_next, str) and raw_next else None

    raw_delta = payload.get("@odata.deltaLink")
    delta_link = validate_graph_url(raw_delta) if isinstance(raw_delta, str) and raw_delta else None
    return items, next_link, delta_link


async def list_calendar_view(
    http: httpx.AsyncClient,
    *,
    start_datetime: str,
    end_datetime: str,
    calendar_id: str | None = None,
    timezone: str | None = None,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Query delegated calendar events in a bounded window (with user time zone)."""
    bounded_limit = max(1, min(limit, 50))
    if calendar_id:
        safe_cal = quote(calendar_id, safe="")
        url = f"{GRAPH_API_BASE}/me/calendars/{safe_cal}/calendarView"
    else:
        url = f"{GRAPH_API_BASE}/me/calendarView"

    params: dict[str, str] = {
        "startDateTime": start_datetime,
        "endDateTime": end_datetime,
        "$top": str(bounded_limit),
        "$orderby": "start/dateTime asc",
        "$select": _EVENT_SELECT,
    }
    payload = await _request_json(
        http,
        url,
        params=params,
        headers=_timezone_headers(timezone),
    )
    raw_value = payload.get("value")
    if not isinstance(raw_value, list):
        return []
    return [entry for entry in raw_value if isinstance(entry, dict)][:bounded_limit]


__all__ = (
    "GRAPH_API_BASE",
    "GRAPH_HOST",
    "fetch_me",
    "fetch_me_email",
    "get_message",
    "list_calendar_view",
    "list_calendar_view_delta_page",
    "list_calendars",
    "list_conversation_messages",
    "list_mail_folders",
    "list_message_attachments",
    "list_messages_delta_page",
    "search_messages",
    "validate_graph_url",
)
