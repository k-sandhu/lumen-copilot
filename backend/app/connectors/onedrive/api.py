"""Thin Microsoft Graph v1.0 REST helpers for OneDrive — plain httpx (ADR-0019).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to the connector's fixed allowlist) and
returns plain dict/bytes projections of Microsoft Graph v1.0 responses; nothing
vendor-typed escapes to callers (ADR-0004).

All requests target ``https://graph.microsoft.com/v1.0``:

* ``GET /v1.0/me`` — post-exchange identity & health probe;
* ``GET /v1.0/me/drive`` & ``GET /v1.0/drives/{drive_id}`` — drive metadata;
* ``GET /v1.0/drives/{drive_id}/items/{item_id}`` & ``/root:{path}:`` — item
  metadata & path resolution;
* ``GET /v1.0/drives/{drive_id}/root/children`` & ``/items/{item_id}/children``
  — paged tree browsing & folder subtree enumeration;
* ``GET /v1.0/drives/{drive_id}/root/delta`` — baseline cursor capture
  (``?token=latest``) & incremental change feed replay;
* ``GET /v1.0/drives/{drive_id}/items/{item_id}/permissions`` — per-item
  effective permissions;
* ``GET /v1.0/drives/{drive_id}/items/{item_id}/content`` — bounded streaming
  file downloads (never dials unpinned ``@microsoft.graph.downloadUrl`` hosts).

No user-supplied URL is ever dialled: every request target is built here from
validated identifiers, and Graph ``@odata.nextLink`` / ``@odata.deltaLink`` URLs
are validated against the pinned ``https://graph.microsoft.com/v1.0/`` prefix
before dialling.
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

# Default page size for Microsoft Graph collection / delta calls.
_PAGE_LIMIT = 100

# Upper bound on paginated pages per single API list call (defensive guard
# against a misbehaving server looping pagination forever).
_MAX_PAGINATION_PAGES = 200

# Stream chunk size for bounded file downloads.
_STREAM_CHUNK_BYTES = 64 * 1024

# Graph error codes signalling an expired/invalid delta sync token (HTTP 400/410).
_EXPIRED_DELTA_CODES = frozenset({"syncStateNotFound", "resyncRequired", "invalidDeltaToken"})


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
            raise CursorExpiredError("onedrive delta cursor URL is outside pinned Graph host")
        raise ConnectorError(
            "onedrive graph pagination link escaped pinned host",
            code="onedrive_api_error",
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
    allow_not_found: bool = False,
) -> httpx.Response | None:
    """One guarded GET with bounded 429 backoff; typed errors, never vendor ones."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, params=params)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"onedrive graph api unreachable: {type(exc).__name__}",
                code="onedrive_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if _is_expired_delta_error(response):
            raise CursorExpiredError("onedrive delta sync cursor expired")
        if response.status_code == 401:
            raise ConnectorError(
                "onedrive graph api authentication failed (token expired or revoked)",
                code="onedrive_auth_error",
            )
        if allow_not_found and response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise ConnectorError(
                f"onedrive graph api returned {response.status_code}",
                code="onedrive_api_error",
            )
        return response
    raise ConnectorError(
        f"onedrive graph api returned {last_status}",
        code="onedrive_rate_limited",
    )


def _decode_json_dict(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "onedrive graph api returned a non-JSON body",
            code="onedrive_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "onedrive graph api returned an unexpected shape",
            code="onedrive_api_error",
        )
    return payload


async def _request_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    response = await _request(http, url, params=params)
    assert response is not None  # allow_not_found is False
    return _decode_json_dict(response)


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
        "onedrive graph pagination exceeded safety limit",
        code="onedrive_api_error",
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
                    raise CursorExpiredError("onedrive delta sync cursor expired")
                if response.status_code == 401:
                    raise ConnectorError(
                        "onedrive graph api authentication failed (token expired or revoked)",
                        code="onedrive_auth_error",
                    )
                if response.status_code >= 400:
                    raise ConnectorError(
                        f"onedrive graph api returned {response.status_code}",
                        code="onedrive_api_error",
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
                f"onedrive graph api unreachable: {type(exc).__name__}",
                code="onedrive_unreachable",
            ) from exc
    raise ConnectorError(
        f"onedrive graph api returned {last_status}",
        code="onedrive_rate_limited",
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


async def get_my_drive(http: httpx.AsyncClient) -> dict[str, Any]:
    """Fetch the signed-in user's primary OneDrive metadata (``GET /v1.0/me/drive``)."""
    return await _request_json(http, f"{GRAPH_API_BASE}/me/drive")


async def get_drive(http: httpx.AsyncClient, *, drive_id: str) -> dict[str, Any]:
    """Fetch a specific OneDrive's metadata (``GET /v1.0/drives/{drive_id}``)."""
    safe_drive = quote(drive_id, safe="")
    return await _request_json(http, f"{GRAPH_API_BASE}/drives/{safe_drive}")


async def get_item(
    http: httpx.AsyncClient, *, drive_id: str, item_id: str
) -> dict[str, Any] | None:
    """Fetch one driveItem by id, returning ``None`` if deleted/missing (404)."""
    safe_drive = quote(drive_id, safe="")
    safe_item = quote(item_id, safe="")
    response = await _request(
        http,
        f"{GRAPH_API_BASE}/drives/{safe_drive}/items/{safe_item}",
        allow_not_found=True,
    )
    if response is None:
        return None
    return _decode_json_dict(response)


async def get_item_by_path(
    http: httpx.AsyncClient, *, drive_id: str, folder_path: str
) -> dict[str, Any] | None:
    """Resolve a normalized OneDrive path (e.g. ``/Engineering``) to its driveItem."""
    safe_drive = quote(drive_id, safe="")
    encoded_path = quote(folder_path, safe="/")
    response = await _request(
        http,
        f"{GRAPH_API_BASE}/drives/{safe_drive}/root:{encoded_path}:",
        allow_not_found=True,
    )
    if response is None:
        return None
    return _decode_json_dict(response)


async def list_children(
    http: httpx.AsyncClient,
    *,
    drive_id: str,
    item_id: str | None = None,
    top: int = _PAGE_LIMIT,
) -> list[dict[str, Any]]:
    """List all direct children of the drive root or ``item_id`` (paginated)."""
    safe_drive = quote(drive_id, safe="")
    if item_id is None:
        url = f"{GRAPH_API_BASE}/drives/{safe_drive}/root/children"
    else:
        safe_item = quote(item_id, safe="")
        url = f"{GRAPH_API_BASE}/drives/{safe_drive}/items/{safe_item}/children"
    return await _paginate_value(http, url, params={"$top": str(top)})


async def list_children_page(
    http: httpx.AsyncClient,
    *,
    drive_id: str,
    item_id: str | None = None,
    next_link: str | None = None,
    top: int = _PAGE_LIMIT,
) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch ONE page of children for paged tree browsing."""
    if next_link is not None:
        url = validate_graph_url(next_link)
        payload = await _request_json(http, url)
    else:
        safe_drive = quote(drive_id, safe="")
        if item_id is None:
            url = f"{GRAPH_API_BASE}/drives/{safe_drive}/root/children"
        else:
            safe_item = quote(item_id, safe="")
            url = f"{GRAPH_API_BASE}/drives/{safe_drive}/items/{safe_item}/children"
        payload = await _request_json(http, url, params={"$top": str(top)})

    raw_value = payload.get("value")
    items = (
        [entry for entry in raw_value if isinstance(entry, dict)]
        if isinstance(raw_value, list)
        else []
    )
    raw_next = payload.get("@odata.nextLink")
    validated_next = (
        validate_graph_url(raw_next) if isinstance(raw_next, str) and raw_next else None
    )
    return items, validated_next


async def list_drive_delta_page(
    http: httpx.AsyncClient,
    *,
    drive_id: str,
    delta_url: str | None = None,
    token_latest: bool = False,
) -> tuple[list[dict[str, Any]], str | None, str | None]:
    """Fetch ONE page of ``/drives/{drive_id}/root/delta``.

    Returns ``(items, next_link, delta_link)``. Both links are validated against
    the pinned ``graph.microsoft.com`` host before returning.
    """
    if delta_url is not None:
        url = validate_graph_url(delta_url, as_cursor=True)
        payload = await _request_json(http, url)
    else:
        safe_drive = quote(drive_id, safe="")
        url = f"{GRAPH_API_BASE}/drives/{safe_drive}/root/delta"
        params = {"token": "latest"} if token_latest else {"$top": str(_PAGE_LIMIT)}
        payload = await _request_json(http, url, params=params)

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


async def list_item_permissions(
    http: httpx.AsyncClient, *, drive_id: str, item_id: str
) -> list[dict[str, Any]]:
    """List effective permissions of one driveItem (paginated)."""
    safe_drive = quote(drive_id, safe="")
    safe_item = quote(item_id, safe="")
    return await _paginate_value(
        http, f"{GRAPH_API_BASE}/drives/{safe_drive}/items/{safe_item}/permissions"
    )


async def download_item_content(
    http: httpx.AsyncClient,
    *,
    drive_id: str,
    item_id: str,
    max_bytes: int,
) -> bytes | None:
    """Download one driveItem's bytes under ``max_bytes``; ``None`` = over cap.

    Always dials the pinned ``graph.microsoft.com`` ``/content`` endpoint rather
    than any unpinned ``@microsoft.graph.downloadUrl``.
    """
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
    "download_item_content",
    "fetch_me_email",
    "get_drive",
    "get_item",
    "get_item_by_path",
    "get_my_drive",
    "list_children",
    "list_children_page",
    "list_drive_delta_page",
    "list_item_permissions",
    "validate_graph_url",
)
