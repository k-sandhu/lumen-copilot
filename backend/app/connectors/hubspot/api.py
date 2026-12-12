"""Thin HubSpot REST API helpers — plain httpx, no vendor SDK (ADR-0019 §4/§5).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to the connector's fixed allowlist) and
returns plain dict/list projections of HubSpot's versioned REST responses;
nothing vendor-typed escapes to callers (ADR-0004).

All requests target ``https://api.hubapi.com``:

* ``GET  /settings/v3/users/me`` — post-exchange identity & health probe;
* ``GET  /crm/v3/owners`` — CRM owner directory (owner ID → email + teams);
* ``GET  /settings/v3/users`` — HubSpot user directory (user ID → email + teams);
* ``GET  /settings/v3/users/teams`` — HubSpot team directory (team ID → members);
* ``GET  /crm/v3/objects/{objectType}`` — full listing + archived-object
  reconciliation (``archived=true``);
* ``POST /crm/v3/objects/{objectType}/search`` — incremental
  ``hs_lastmodifieddate`` search and team/owner cascade re-enumeration;
* ``GET  /cms/v3/knowledge-base/articles`` — Knowledge Base article listing &
  incremental ``updatedAfter`` replay.

No user-supplied URL is ever dialled: every request target is built here from
constant host bases and validated identifiers, so a request leaving the pinned
host set is impossible by construction.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Pinned HubSpot REST API host.
API_HOST_BASE = "https://api.hubapi.com"

# Bounded 429 handling: attempts and ceiling on a server-suggested wait.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Page size for HubSpot v3 CRM & CMS endpoints (100 is HubSpot's standard max).
_PAGE_LIMIT = 100

# Defensive upper bound on paginated pages per list/search call.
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
    params: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
) -> httpx.Response:
    """One guarded HTTP request with bounded 429 backoff; typed errors only."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.request(method, url, params=params, json=json_body)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"hubspot api unreachable: {type(exc).__name__}",
                code="hubspot_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("hubspot sync cursor expired (HTTP 410)")
        if response.status_code >= 400:
            raise ConnectorError(
                f"hubspot api returned {response.status_code}",
                code="hubspot_api_error",
            )
        return response
    raise ConnectorError(
        f"hubspot api returned {last_status}",
        code="hubspot_rate_limited",
    )


async def _request_json(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    params: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    response = await _request(http, method, url, params=params, json_body=json_body)
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "hubspot api returned a non-JSON body",
            code="hubspot_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "hubspot api returned an unexpected shape",
            code="hubspot_api_error",
        )
    return payload


def _next_after(payload: Mapping[str, Any]) -> str | None:
    """Extract HubSpot v3 ``paging.next.after`` cursor token, or ``None``."""
    paging = payload.get("paging")
    if not isinstance(paging, Mapping):
        return None
    nxt = paging.get("next")
    if not isinstance(nxt, Mapping):
        return None
    after = nxt.get("after")
    return after if isinstance(after, str) and after else None


async def _paginate_get_results(
    http: httpx.AsyncClient,
    url: str,
    *,
    base_params: dict[str, str] | None = None,
    max_items: int | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Collect ``results`` across HubSpot ``after``-paginated GET responses.

    Returns ``(items, truncated_by_max)``.
    """
    items: list[dict[str, Any]] = []
    after: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(_MAX_PAGINATION_PAGES):
        params: dict[str, str] = dict(base_params) if base_params else {}
        params["limit"] = str(_PAGE_LIMIT)
        if after is not None:
            params["after"] = after
        payload = await _request_json(http, "GET", url, params=params)
        batch = payload.get("results")
        if not isinstance(batch, list):
            return items, False
        for entry in batch:
            if isinstance(entry, dict):
                items.append(entry)
                if max_items is not None and len(items) > max_items:
                    return items, True
        next_cursor = _next_after(payload)
        if next_cursor is None or next_cursor in seen_cursors:
            return items, False
        seen_cursors.add(next_cursor)
        after = next_cursor
    raise ConnectorError(
        "hubspot pagination exceeded safety limit",
        code="hubspot_api_error",
    )


async def fetch_me_email(http: httpx.AsyncClient) -> str | None:
    """Authenticated HubSpot user email via ``GET /settings/v3/users/me``."""
    payload = await _request_json(http, "GET", f"{API_HOST_BASE}/settings/v3/users/me")
    for key in ("email", "user"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


async def list_owners(http: httpx.AsyncClient) -> list[dict[str, Any]]:
    """List HubSpot CRM owners (including archived to detect deactivated owners)."""
    items, _ = await _paginate_get_results(
        http,
        f"{API_HOST_BASE}/crm/v3/owners",
        base_params={"archived": "false"},
    )
    return items


async def list_users(http: httpx.AsyncClient) -> list[dict[str, Any]]:
    """List HubSpot portal users with primary/secondary team memberships."""
    items, _ = await _paginate_get_results(
        http,
        f"{API_HOST_BASE}/settings/v3/users",
    )
    return items


async def list_teams(http: httpx.AsyncClient) -> list[dict[str, Any]]:
    """List HubSpot teams and their member user IDs."""
    payload = await _request_json(http, "GET", f"{API_HOST_BASE}/settings/v3/users/teams")
    raw = payload.get("results")
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, dict)]


async def list_crm_objects(
    http: httpx.AsyncClient,
    *,
    object_type: str,
    properties: Sequence[str],
    archived: bool = False,
    max_items: int | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """List all active or archived CRM v3 objects of ``object_type``."""
    safe_type = quote(object_type, safe="")
    params: dict[str, str] = {"archived": "true" if archived else "false"}
    if properties:
        params["properties"] = ",".join(properties)
    return await _paginate_get_results(
        http,
        f"{API_HOST_BASE}/crm/v3/objects/{safe_type}",
        base_params=params,
        max_items=max_items,
    )


async def search_crm_objects_page(
    http: httpx.AsyncClient,
    *,
    object_type: str,
    properties: Sequence[str],
    filter_groups: Sequence[Mapping[str, Any]],
    after: str | None = None,
    limit: int = _PAGE_LIMIT,
    sort_property: str = "hs_lastmodifieddate",
) -> dict[str, Any]:
    """Execute ONE page of a HubSpot CRM v3 Search API query."""
    safe_type = quote(object_type, safe="")
    body: dict[str, Any] = {
        "filterGroups": [dict(group) for group in filter_groups],
        "sorts": [{"propertyName": sort_property, "direction": "ASCENDING"}],
        "properties": list(properties),
        "limit": limit,
    }
    if after is not None:
        body["after"] = after
    return await _request_json(
        http,
        "POST",
        f"{API_HOST_BASE}/crm/v3/objects/{safe_type}/search",
        json_body=body,
    )


async def list_kb_articles_page(
    http: httpx.AsyncClient,
    *,
    updated_after: str | None = None,
    after: str | None = None,
    limit: int = _PAGE_LIMIT,
) -> dict[str, Any]:
    """Fetch ONE page of HubSpot CMS Knowledge Base articles."""
    params: dict[str, str] = {"limit": str(limit)}
    if updated_after is not None:
        params["updatedAfter"] = updated_after
    if after is not None:
        params["after"] = after
    return await _request_json(
        http,
        "GET",
        f"{API_HOST_BASE}/cms/v3/knowledge-base/articles",
        params=params,
    )


async def list_kb_articles(
    http: httpx.AsyncClient,
    *,
    updated_after: str | None = None,
    max_items: int | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """List all HubSpot Knowledge Base articles (optionally filtered by ``updatedAfter``)."""
    base_params: dict[str, str] = {}
    if updated_after is not None:
        base_params["updatedAfter"] = updated_after
    return await _paginate_get_results(
        http,
        f"{API_HOST_BASE}/cms/v3/knowledge-base/articles",
        base_params=base_params,
        max_items=max_items,
    )


__all__ = (
    "API_HOST_BASE",
    "fetch_me_email",
    "list_crm_objects",
    "list_kb_articles",
    "list_kb_articles_page",
    "list_owners",
    "list_teams",
    "list_users",
    "search_crm_objects_page",
)
