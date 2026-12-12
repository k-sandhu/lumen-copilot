"""Thin Microsoft Graph v1.0 SharePoint REST helpers — plain httpx, no vendor SDK.

Issue #956, ADR-0019 §4/§5. Every function takes the **framework-supplied
guarded client** (``run.http`` — already authenticated, host-pinned to the
connector's fixed allowlist) and returns plain dict/bytes projections of
Microsoft Graph v1.0 responses; nothing vendor-typed escapes to callers
(ADR-0004).

All requests target ``https://graph.microsoft.com/v1.0``:

* ``GET /v1.0/me`` — post-exchange identity & health probe;
* ``GET /v1.0/sites`` & ``GET /v1.0/sites/{site_id}`` — paginated permitted
  site browsing & site metadata;
* ``GET /v1.0/sites/{site_id}/drives`` — paginated document library browsing;
* ``GET /v1.0/sites/{site_id}/permissions`` — site-level permission digest;
* ``GET /v1.0/drives/{drive_id}/root/delta`` — initial & incremental document
  library delta feed with ``@odata.nextLink`` / ``@odata.deltaLink``;
* ``GET /v1.0/drives/{drive_id}/items/{item_id}`` & ``/children`` — item
  metadata & folder descendant enumeration for cascade re-examination;
* ``GET /v1.0/drives/{drive_id}/items/{item_id}/permissions`` — effective
  item/folder/library permissions (direct + ``inheritedFrom``);
* ``GET /v1.0/drives/{drive_id}/items/{item_id}/content`` — bounded streaming
  file downloads.

No user-supplied URL is ever dialled: every request target is built here from
validated identifiers, and Graph ``@odata.nextLink`` / ``@odata.deltaLink`` URLs
are strictly validated against the pinned ``https://graph.microsoft.com/v1.0/``
prefix before dialling (SSRF guard, ADR-0009 §3).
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

# Page size for Microsoft Graph collection / delta calls.
_PAGE_LIMIT = 50

# Upper bound on paginated pages per single API list call (defensive guard
# against a misbehaving server looping pagination forever).
_MAX_PAGINATION_PAGES = 200

# Stream chunk size for bounded file downloads.
_STREAM_CHUNK_BYTES = 64 * 1024

# Graph error codes signalling an expired/invalid delta sync token (HTTP 400/410).
_EXPIRED_DELTA_CODES = frozenset(
    {
        "syncStateNotFound",
        "resyncRequired",
        "invalidDeltaToken",
        "resyncApplyDifferences",
        "resyncUploadDifferences",
    }
)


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
            raise CursorExpiredError("sharepoint delta cursor URL is outside pinned Graph host")
        raise ConnectorError(
            "sharepoint graph pagination link escaped pinned host",
            code="sharepoint_api_error",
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
    """True when Graph signals an expired delta sync state (HTTP 410 or 400 code)."""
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
    allow_not_found: bool = False,
) -> httpx.Response | None:
    """One guarded GET with bounded 429 backoff; typed errors, never vendor ones."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, params=params)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"sharepoint graph api unreachable: {type(exc).__name__}",
                code="sharepoint_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if _is_expired_delta_error(response):
            raise CursorExpiredError("sharepoint delta sync cursor expired")
        if allow_not_found and response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise ConnectorError(
                f"sharepoint graph api returned {response.status_code}",
                code="sharepoint_api_error",
            )
        return response
    raise ConnectorError(
        f"sharepoint graph api returned {last_status}",
        code="sharepoint_rate_limited",
    )


async def _request_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    response = await _request(http, url, params=params)
    assert response is not None  # allow_not_found is False
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "sharepoint graph api returned a non-JSON body",
            code="sharepoint_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "sharepoint graph api returned an unexpected shape",
            code="sharepoint_api_error",
        )
    return payload


async def _paginate_value(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Collect all ``value`` entries across ``@odata.nextLink`` paginated Graph responses."""
    items: list[dict[str, Any]] = []
    next_url: str | None = url
    current_params = params
    for _ in range(_MAX_PAGINATION_PAGES):
        assert next_url is not None
        payload = await _request_json(http, next_url, params=current_params)
        current_params = None  # @odata.nextLink already encodes query parameters
        batch = payload.get("value")
        if isinstance(batch, list):
            items.extend(entry for entry in batch if isinstance(entry, dict))
        raw_next = payload.get("@odata.nextLink")
        if not isinstance(raw_next, str) or not raw_next:
            return items
        next_url = validate_graph_url(raw_next)
    raise ConnectorError(
        "sharepoint graph pagination exceeded safety limit",
        code="sharepoint_api_error",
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


async def _stream_capped(
    http: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
) -> bytes | None:
    """Stream one guarded GET under ``max_bytes``; ``None`` = over the cap."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            async with http.stream("GET", url) as response:
                if response.status_code == 429:
                    last_status = 429
                    if attempt < _MAX_ATTEMPTS - 1:
                        await asyncio.sleep(_retry_after_seconds(response))
                    continue
                if response.status_code == 410:
                    raise CursorExpiredError("sharepoint delta sync cursor expired")
                if response.status_code >= 400:
                    raise ConnectorError(
                        f"sharepoint graph api returned {response.status_code}",
                        code="sharepoint_api_error",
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
                f"sharepoint graph api unreachable: {type(exc).__name__}",
                code="sharepoint_unreachable",
            ) from exc
    raise ConnectorError(
        f"sharepoint graph api returned {last_status}",
        code="sharepoint_rate_limited",
    )


async def fetch_me_email(http: httpx.AsyncClient) -> str | None:
    """Authenticated Microsoft Entra account email via ``GET /v1.0/me``, or ``None``."""
    payload = await _request_json(
        http,
        f"{GRAPH_API_BASE}/me",
        params={"$select": "mail,userPrincipalName"},
    )
    mail = payload.get("mail")
    if isinstance(mail, str) and mail.strip():
        return mail.strip()
    upn = payload.get("userPrincipalName")
    if isinstance(upn, str) and upn.strip():
        return upn.strip()
    return None


async def list_sites_page(
    http: httpx.AsyncClient,
    *,
    search: str = "*",
    top: int = _PAGE_LIMIT,
    page_url: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch ONE page of permitted SharePoint sites (``GET /v1.0/sites``).

    Returns ``(sites, next_page_url)``. Any ``page_url`` or returned
    ``@odata.nextLink`` is strictly validated against ``graph.microsoft.com``.
    """
    if page_url is not None:
        url = validate_graph_url(page_url)
        payload = await _request_json(http, url)
    else:
        bounded_top = max(1, min(top, _PAGE_LIMIT))
        params: dict[str, str] = {"$top": str(bounded_top)}
        if search.strip():
            params["search"] = search.strip()
        payload = await _request_json(http, f"{GRAPH_API_BASE}/sites", params=params)

    raw_value = payload.get("value")
    sites = (
        [entry for entry in raw_value if isinstance(entry, dict)]
        if isinstance(raw_value, list)
        else []
    )
    raw_next = payload.get("@odata.nextLink")
    next_link = validate_graph_url(raw_next) if isinstance(raw_next, str) and raw_next else None
    return sites, next_link


async def get_site(http: httpx.AsyncClient, *, site_id: str) -> dict[str, Any]:
    """Fetch one SharePoint site's metadata (``GET /v1.0/sites/{site_id}``)."""
    safe_site = quote(site_id, safe=",")
    return await _request_json(http, f"{GRAPH_API_BASE}/sites/{safe_site}")


async def list_site_permissions(http: httpx.AsyncClient, *, site_id: str) -> list[dict[str, Any]]:
    """List permissions on a SharePoint site (``GET /v1.0/sites/{site_id}/permissions``)."""
    safe_site = quote(site_id, safe=",")
    return await _paginate_value(http, f"{GRAPH_API_BASE}/sites/{safe_site}/permissions")


async def list_site_drives_page(
    http: httpx.AsyncClient,
    *,
    site_id: str,
    top: int = _PAGE_LIMIT,
    page_url: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch ONE page of document libraries in ``site_id``."""
    if page_url is not None:
        url = validate_graph_url(page_url)
        payload = await _request_json(http, url)
    else:
        safe_site = quote(site_id, safe=",")
        bounded_top = max(1, min(top, _PAGE_LIMIT))
        payload = await _request_json(
            http,
            f"{GRAPH_API_BASE}/sites/{safe_site}/drives",
            params={"$top": str(bounded_top)},
        )

    raw_value = payload.get("value")
    drives = (
        [entry for entry in raw_value if isinstance(entry, dict)]
        if isinstance(raw_value, list)
        else []
    )
    raw_next = payload.get("@odata.nextLink")
    next_link = validate_graph_url(raw_next) if isinstance(raw_next, str) and raw_next else None
    return drives, next_link


async def list_site_drives(http: httpx.AsyncClient, *, site_id: str) -> list[dict[str, Any]]:
    """List all document libraries belonging to ``site_id`` (paginated)."""
    safe_site = quote(site_id, safe=",")
    return await _paginate_value(
        http,
        f"{GRAPH_API_BASE}/sites/{safe_site}/drives",
        params={"$top": str(_PAGE_LIMIT)},
    )


async def list_drive_delta_page(
    http: httpx.AsyncClient,
    *,
    drive_id: str,
    delta_url: str | None = None,
) -> tuple[list[dict[str, Any]], str | None, str | None]:
    """Fetch ONE page of a document library's ``/root/delta`` feed.

    Returns ``(items, next_link, delta_link)``. Both ``delta_url`` (when
    replaying a cursor) and returned ``@odata.nextLink`` / ``@odata.deltaLink``
    are strictly validated against pinned ``graph.microsoft.com``.
    """
    if delta_url is not None:
        url = validate_graph_url(delta_url, as_cursor=True)
        payload = await _request_json(http, url)
    else:
        safe_drive = quote(drive_id, safe="")
        url = f"{GRAPH_API_BASE}/drives/{safe_drive}/root/delta"
        payload = await _request_json(http, url, params={"$top": str(_PAGE_LIMIT)})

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


async def get_drive_item(
    http: httpx.AsyncClient, *, drive_id: str, item_id: str
) -> dict[str, Any] | None:
    """Fetch one driveItem's metadata, returning ``None`` if deleted (404)."""
    safe_drive = quote(drive_id, safe="")
    safe_item = quote(item_id, safe="")
    response = await _request(
        http,
        f"{GRAPH_API_BASE}/drives/{safe_drive}/items/{safe_item}",
        allow_not_found=True,
    )
    if response is None:
        return None
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "sharepoint graph api returned a non-JSON body",
            code="sharepoint_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "sharepoint graph api returned an unexpected shape",
            code="sharepoint_api_error",
        )
    return payload


async def list_drive_item_permissions(
    http: httpx.AsyncClient, *, drive_id: str, item_id: str
) -> list[dict[str, Any]]:
    """List effective permissions on one driveItem (direct + ``inheritedFrom``)."""
    safe_drive = quote(drive_id, safe="")
    safe_item = quote(item_id, safe="")
    return await _paginate_value(
        http,
        f"{GRAPH_API_BASE}/drives/{safe_drive}/items/{safe_item}/permissions",
    )


async def list_drive_folder_children(
    http: httpx.AsyncClient, *, drive_id: str, item_id: str
) -> list[dict[str, Any]]:
    """List direct children of a folder (or ``root``) in ``drive_id`` (paginated)."""
    safe_drive = quote(drive_id, safe="")
    if item_id == "root":
        url = f"{GRAPH_API_BASE}/drives/{safe_drive}/root/children"
    else:
        safe_item = quote(item_id, safe="")
        url = f"{GRAPH_API_BASE}/drives/{safe_drive}/items/{safe_item}/children"
    return await _paginate_value(http, url, params={"$top": str(_PAGE_LIMIT)})


async def download_drive_item(
    http: httpx.AsyncClient,
    *,
    drive_id: str,
    item_id: str,
    max_bytes: int,
) -> bytes | None:
    """Download one drive item's bytes under ``max_bytes``; ``None`` = over cap."""
    safe_drive = quote(drive_id, safe="")
    safe_item = quote(item_id, safe="")
    return await _stream_capped(
        http,
        f"{GRAPH_API_BASE}/drives/{safe_drive}/items/{safe_item}/content",
        max_bytes=max_bytes,
    )


__all__ = (
    "GRAPH_API_BASE",
    "GRAPH_HOST",
    "download_drive_item",
    "fetch_me_email",
    "get_drive_item",
    "get_site",
    "list_drive_delta_page",
    "list_drive_folder_children",
    "list_drive_item_permissions",
    "list_site_drives",
    "list_site_drives_page",
    "list_site_permissions",
    "list_sites_page",
    "validate_graph_url",
)
