"""Thin Notion REST API v1 helpers — plain httpx, no vendor SDK (issue #1129, ADR-0019).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to ``api.notion.com``) and returns plain
dict projections of the versioned Notion REST responses; nothing vendor-typed
leaves this module's callers (ADR-0004). There is no user-supplied URL
anywhere: every request targets ``https://api.notion.com/v1`` paths built here.

Fault posture:

* **429 / Retry-After** — bounded backoff up to :data:`_MAX_ATTEMPTS`, never in
  the request path (connectors run only inside the Celery sync task);
* **HTTP 410** — incremental cursor expired: raised as the typed
  :class:`~app.connectors.base.CursorExpiredError` so the framework clears the
  cursor and falls back to a full resync (ADR-0019 §3);
* **HTTP 404** — typed :class:`~app.connectors.base.ConnectorError` with
  ``code="notion_not_found"`` so callers can distinguish unshared/removed items;
* anything else non-2xx or malformed JSON — typed, vendor-free
  :class:`~app.connectors.base.ConnectorError` with ``code="notion_api_error"``.
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Pinned REST base (host: api.notion.com) and API revision header.
API_BASE = "https://api.notion.com/v1"
NOTION_API_VERSION = "2022-06-28"

# Bounded 429 retry posture.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Notion's maximum page_size for search, database queries, block children, and users.
_PAGE_SIZE = 100
_MAX_USER_PAGES = 20


def _retry_after_seconds(response: httpx.Response) -> float:
    raw = response.headers.get("Retry-After", "1")
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 1.0
    return max(0.0, min(seconds, _MAX_RETRY_AFTER_SECONDS))


def _headers() -> dict[str, str]:
    return {"Notion-Version": NOTION_API_VERSION}


async def _request_json(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    params: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One guarded Notion request with bounded 429 backoff; typed errors only."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=_headers(),
            )
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"notion api unreachable: {type(exc).__name__}", code="notion_unreachable"
            ) from exc

        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("notion sync cursor expired (HTTP 410)")
        if response.status_code == 404:
            raise ConnectorError("notion api returned 404", code="notion_not_found")
        if response.status_code >= 400:
            # Status only — never surface raw vendor error bodies.
            raise ConnectorError(
                f"notion api returned {response.status_code}", code="notion_api_error"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise ConnectorError(
                "notion api returned a non-JSON body", code="notion_api_error"
            ) from exc
        if not isinstance(payload, dict):
            raise ConnectorError("notion api returned an unexpected shape", code="notion_api_error")
        return payload

    raise ConnectorError(f"notion api returned {last_status}", code="notion_rate_limited")


async def get_bot_user(http: httpx.AsyncClient) -> dict[str, Any]:
    """Retrieve the authenticated Notion bot user (``GET /v1/users/me``)."""
    return await _request_json(http, "GET", f"{API_BASE}/users/me")


async def fetch_account_email(http: httpx.AsyncClient) -> str | None:
    """Extract the connecting Notion owner's email from ``GET /v1/users/me``."""
    payload = await get_bot_user(http)
    person = payload.get("person")
    if isinstance(person, dict):
        email = person.get("email")
        if isinstance(email, str) and email:
            return email
    bot = payload.get("bot")
    if isinstance(bot, dict):
        owner = bot.get("owner")
        if isinstance(owner, dict):
            user = owner.get("user")
            if isinstance(user, dict):
                owner_person = user.get("person")
                if isinstance(owner_person, dict):
                    email = owner_person.get("email")
                    if isinstance(email, str) and email:
                        return email
    return None


async def search_page(
    http: httpx.AsyncClient,
    *,
    filter_object: str | None = None,
    start_cursor: str | None = None,
    page_size: int = _PAGE_SIZE,
    sort_descending: bool = True,
) -> dict[str, Any]:
    """Fetch one page from ``POST /v1/search`` sorted by ``last_edited_time``."""
    body: dict[str, Any] = {
        "page_size": page_size,
        "sort": {
            "direction": "descending" if sort_descending else "ascending",
            "timestamp": "last_edited_time",
        },
    }
    if filter_object is not None:
        body["filter"] = {"property": "object", "value": filter_object}
    if start_cursor is not None:
        body["start_cursor"] = start_cursor
    return await _request_json(http, "POST", f"{API_BASE}/search", json_body=body)


async def get_page(http: httpx.AsyncClient, page_id: str) -> dict[str, Any]:
    """Retrieve one page's metadata and properties (``GET /v1/pages/{id}``)."""
    safe_id = quote(page_id, safe="")
    return await _request_json(http, "GET", f"{API_BASE}/pages/{safe_id}")


async def get_database(http: httpx.AsyncClient, database_id: str) -> dict[str, Any]:
    """Retrieve one database's metadata (``GET /v1/databases/{id}``)."""
    safe_id = quote(database_id, safe="")
    return await _request_json(http, "GET", f"{API_BASE}/databases/{safe_id}")


async def query_database_page(
    http: httpx.AsyncClient,
    database_id: str,
    *,
    start_cursor: str | None = None,
    page_size: int = _PAGE_SIZE,
    filter_obj: dict[str, Any] | None = None,
    sorts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fetch one page of items from ``POST /v1/databases/{id}/query``."""
    safe_id = quote(database_id, safe="")
    body: dict[str, Any] = {"page_size": page_size}
    if start_cursor is not None:
        body["start_cursor"] = start_cursor
    if filter_obj is not None:
        body["filter"] = filter_obj
    if sorts is not None:
        body["sorts"] = sorts
    return await _request_json(
        http, "POST", f"{API_BASE}/databases/{safe_id}/query", json_body=body
    )


async def list_block_children_page(
    http: httpx.AsyncClient,
    block_id: str,
    *,
    start_cursor: str | None = None,
    page_size: int = _PAGE_SIZE,
) -> dict[str, Any]:
    """Fetch one page of child blocks (``GET /v1/blocks/{id}/children``)."""
    safe_id = quote(block_id, safe="")
    params: dict[str, str] = {"page_size": str(page_size)}
    if start_cursor is not None:
        params["start_cursor"] = start_cursor
    return await _request_json(http, "GET", f"{API_BASE}/blocks/{safe_id}/children", params=params)


async def list_users_email_map(http: httpx.AsyncClient) -> dict[str, str]:
    """Build a bounded ``user_id -> email`` lookup via ``GET /v1/users``."""
    emails: dict[str, str] = {}
    cursor: str | None = None
    for _ in range(_MAX_USER_PAGES):
        params: dict[str, str] = {"page_size": str(_PAGE_SIZE)}
        if cursor is not None:
            params["start_cursor"] = cursor
        payload = await _request_json(http, "GET", f"{API_BASE}/users", params=params)
        results = payload.get("results")
        if isinstance(results, list):
            for entry in results:
                if not isinstance(entry, dict):
                    continue
                uid = entry.get("id")
                person = entry.get("person")
                if (
                    isinstance(uid, str)
                    and uid
                    and isinstance(person, dict)
                    and isinstance(person.get("email"), str)
                    and person["email"]
                ):
                    emails[uid] = person["email"]
        if payload.get("has_more") is True and isinstance(payload.get("next_cursor"), str):
            next_cursor = payload["next_cursor"]
            if next_cursor:
                cursor = next_cursor
                continue
        break
    return emails


__all__ = (
    "API_BASE",
    "NOTION_API_VERSION",
    "fetch_account_email",
    "get_bot_user",
    "get_database",
    "get_page",
    "list_block_children_page",
    "list_users_email_map",
    "query_database_page",
    "search_page",
)
