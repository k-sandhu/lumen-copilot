"""Thin Intercom REST API v2.11 helpers — plain httpx, no vendor SDK (ADR-0019 §4/§5).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to ``app.intercom.com`` / ``api.intercom.io``)
and returns plain dict/list projections of Intercom REST API v2.11 responses;
nothing vendor-typed escapes to callers (ADR-0004).

All requests target ``https://api.intercom.io`` with ``Intercom-Version: 2.11``
and ``Accept: application/json``. No user-supplied URL is ever dialled: every
request target is built from constants and validated/escaped Intercom IDs.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Pinned Intercom REST API host (ADR-0019 §5).
API_BASE = "https://api.intercom.io"
INTERCOM_API_VERSION = "2.11"

# Standard headers sent on every Intercom REST API v2.11 call (immutable, P3).
_BASE_HEADERS = MappingProxyType(
    {
        "Accept": "application/json",
        "Intercom-Version": INTERCOM_API_VERSION,
    }
)

# Bounded 429 handling: attempts and ceiling on a server-suggested wait.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Page size and pagination safety cap.
_PAGE_SIZE = 50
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
    method: str,
    url: str,
    *,
    params: Mapping[str, str] | None = None,
    json_body: Mapping[str, Any] | None = None,
    allow_not_found: bool = False,
) -> httpx.Response | None:
    """One guarded Intercom HTTP request with bounded 429 backoff; typed errors only."""
    headers = dict(_BASE_HEADERS)
    if json_body is not None:
        headers["Content-Type"] = "application/json"

    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"intercom api unreachable: {type(exc).__name__}",
                code="intercom_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("intercom sync cursor expired (HTTP 410)")
        if allow_not_found and response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise ConnectorError(
                f"intercom api returned {response.status_code}",
                code="intercom_api_error",
            )
        return response
    raise ConnectorError(
        f"intercom api returned {last_status}",
        code="intercom_rate_limited",
    )


async def _request_json(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    params: Mapping[str, str] | None = None,
    json_body: Mapping[str, Any] | None = None,
    allow_not_found: bool = False,
) -> dict[str, Any] | None:
    response = await _request(
        http,
        method,
        url,
        params=params,
        json_body=json_body,
        allow_not_found=allow_not_found,
    )
    if response is None:
        return None
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "intercom api returned a non-JSON body",
            code="intercom_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "intercom api returned an unexpected shape",
            code="intercom_api_error",
        )
    return payload


def extract_next_cursor(payload: Mapping[str, Any]) -> str | None:
    """Extract Intercom cursor pagination token ``pages.next.starting_after``."""
    pages = payload.get("pages")
    if not isinstance(pages, Mapping):
        return None
    nxt = pages.get("next")
    if isinstance(nxt, Mapping):
        token = nxt.get("starting_after")
        if isinstance(token, str) and token:
            return token
    return None


async def fetch_me(http: httpx.AsyncClient) -> dict[str, Any]:
    """Fetch authenticated Intercom admin + workspace info via ``GET /me``."""
    payload = await _request_json(http, "GET", f"{API_BASE}/me")
    if payload is None:
        raise ConnectorError("intercom /me returned empty payload", code="intercom_api_error")
    return payload


async def fetch_me_email(http: httpx.AsyncClient) -> str | None:
    """Authenticated Intercom admin email via ``GET /me``, or ``None``."""
    payload = await fetch_me(http)
    email = payload.get("email")
    return email if isinstance(email, str) and email.strip() else None


async def list_admins(http: httpx.AsyncClient) -> list[dict[str, Any]]:
    """Fetch all Intercom workspace admins/teammates via ``GET /admins``."""
    payload = await _request_json(http, "GET", f"{API_BASE}/admins")
    if payload is None:
        return []
    raw = payload.get("admins")
    if not isinstance(raw, list):
        raise ConnectorError(
            "intercom /admins response missing admins list",
            code="intercom_api_error",
        )
    return [dict(item) for item in raw if isinstance(item, Mapping)]


async def list_teams(http: httpx.AsyncClient) -> list[dict[str, Any]]:
    """Fetch all Intercom team inboxes via ``GET /teams``."""
    payload = await _request_json(http, "GET", f"{API_BASE}/teams")
    if payload is None:
        return []
    raw = payload.get("teams")
    if not isinstance(raw, list):
        raise ConnectorError(
            "intercom /teams response missing teams list",
            code="intercom_api_error",
        )
    return [dict(item) for item in raw if isinstance(item, Mapping)]


async def list_conversations(http: httpx.AsyncClient) -> list[dict[str, Any]]:
    """Cursor-paginate all conversations via ``GET /conversations``."""
    items: list[dict[str, Any]] = []
    starting_after: str | None = None
    for _ in range(_MAX_PAGINATION_PAGES):
        params: dict[str, str] = {"per_page": str(_PAGE_SIZE)}
        if starting_after is not None:
            params["starting_after"] = starting_after
        payload = await _request_json(http, "GET", f"{API_BASE}/conversations", params=params)
        if payload is None:
            return items
        batch = payload.get("conversations")
        if not isinstance(batch, list):
            raise ConnectorError(
                "intercom /conversations response missing conversations list",
                code="intercom_api_error",
            )
        items.extend(dict(entry) for entry in batch if isinstance(entry, Mapping))
        nxt = extract_next_cursor(payload)
        if nxt is None or nxt == starting_after:
            return items
        starting_after = nxt
    raise ConnectorError(
        "intercom conversations pagination exceeded safety limit",
        code="intercom_api_error",
    )


async def search_conversations_page(
    http: httpx.AsyncClient,
    *,
    query: Mapping[str, Any],
    starting_after: str | None = None,
    per_page: int = _PAGE_SIZE,
) -> dict[str, Any]:
    """Execute one page of ``POST /conversations/search``."""
    pagination: dict[str, Any] = {"per_page": per_page}
    if starting_after is not None:
        pagination["starting_after"] = starting_after
    body: dict[str, Any] = {
        "query": dict(query),
        "pagination": pagination,
    }
    payload = await _request_json(http, "POST", f"{API_BASE}/conversations/search", json_body=body)
    if payload is None:
        raise ConnectorError(
            "intercom conversations search returned empty payload",
            code="intercom_api_error",
        )
    return payload


async def search_all_conversations(
    http: httpx.AsyncClient,
    *,
    query: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Paginate all conversations matching ``query`` via ``POST /conversations/search``."""
    items: list[dict[str, Any]] = []
    starting_after: str | None = None
    for _ in range(_MAX_PAGINATION_PAGES):
        payload = await search_conversations_page(http, query=query, starting_after=starting_after)
        batch = payload.get("conversations")
        if not isinstance(batch, list):
            raise ConnectorError(
                "intercom conversations search missing conversations list",
                code="intercom_api_error",
            )
        items.extend(dict(entry) for entry in batch if isinstance(entry, Mapping))
        nxt = extract_next_cursor(payload)
        if nxt is None or nxt == starting_after:
            return items
        starting_after = nxt
    raise ConnectorError(
        "intercom conversations search pagination exceeded safety limit",
        code="intercom_api_error",
    )


async def get_conversation(http: httpx.AsyncClient, conversation_id: str) -> dict[str, Any] | None:
    """Fetch one conversation including ``conversation_parts``; ``None`` on 404."""
    safe_id = quote(conversation_id, safe="")
    return await _request_json(
        http,
        "GET",
        f"{API_BASE}/conversations/{safe_id}",
        allow_not_found=True,
    )


async def search_tickets_page(
    http: httpx.AsyncClient,
    *,
    query: Mapping[str, Any],
    starting_after: str | None = None,
    per_page: int = _PAGE_SIZE,
) -> dict[str, Any]:
    """Execute one page of ``POST /tickets/search``."""
    pagination: dict[str, Any] = {"per_page": per_page}
    if starting_after is not None:
        pagination["starting_after"] = starting_after
    body: dict[str, Any] = {
        "query": dict(query),
        "pagination": pagination,
    }
    payload = await _request_json(http, "POST", f"{API_BASE}/tickets/search", json_body=body)
    if payload is None:
        raise ConnectorError(
            "intercom tickets search returned empty payload",
            code="intercom_api_error",
        )
    return payload


async def search_all_tickets(
    http: httpx.AsyncClient,
    *,
    query: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Paginate all tickets matching ``query`` via ``POST /tickets/search``."""
    items: list[dict[str, Any]] = []
    starting_after: str | None = None
    for _ in range(_MAX_PAGINATION_PAGES):
        payload = await search_tickets_page(http, query=query, starting_after=starting_after)
        batch = payload.get("tickets")
        if not isinstance(batch, list):
            raise ConnectorError(
                "intercom tickets search missing tickets list",
                code="intercom_api_error",
            )
        items.extend(dict(entry) for entry in batch if isinstance(entry, Mapping))
        nxt = extract_next_cursor(payload)
        if nxt is None or nxt == starting_after:
            return items
        starting_after = nxt
    raise ConnectorError(
        "intercom tickets search pagination exceeded safety limit",
        code="intercom_api_error",
    )


async def get_ticket(http: httpx.AsyncClient, ticket_id: str) -> dict[str, Any] | None:
    """Fetch one ticket including ``ticket_parts``; ``None`` on 404."""
    safe_id = quote(ticket_id, safe="")
    return await _request_json(
        http,
        "GET",
        f"{API_BASE}/tickets/{safe_id}",
        allow_not_found=True,
    )


async def list_articles(http: httpx.AsyncClient) -> list[dict[str, Any]]:
    """Page-paginate all Help Center articles via ``GET /articles``."""
    items: list[dict[str, Any]] = []
    page = 1
    for _ in range(_MAX_PAGINATION_PAGES):
        payload = await _request_json(
            http,
            "GET",
            f"{API_BASE}/articles",
            params={"per_page": str(_PAGE_SIZE), "page": str(page)},
        )
        if payload is None:
            return items
        batch = payload.get("data")
        if not isinstance(batch, list):
            raise ConnectorError(
                "intercom /articles response missing data list",
                code="intercom_api_error",
            )
        items.extend(dict(entry) for entry in batch if isinstance(entry, Mapping))
        pages = payload.get("pages")
        if not isinstance(pages, Mapping):
            return items
        total_pages = pages.get("total_pages")
        has_next = pages.get("next") is not None
        if isinstance(total_pages, int):
            if page >= total_pages:
                return items
        elif not has_next:
            return items
        if not batch:
            return items
        page += 1
    raise ConnectorError(
        "intercom articles pagination exceeded safety limit",
        code="intercom_api_error",
    )


__all__ = (
    "API_BASE",
    "INTERCOM_API_VERSION",
    "extract_next_cursor",
    "fetch_me",
    "fetch_me_email",
    "get_conversation",
    "get_ticket",
    "list_admins",
    "list_articles",
    "list_conversations",
    "list_teams",
    "search_all_conversations",
    "search_all_tickets",
    "search_conversations_page",
    "search_tickets_page",
)
