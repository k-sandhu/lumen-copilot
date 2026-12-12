"""Thin Box Content API v2 helpers — plain httpx, no vendor SDK (ADR-0019 §4/§5).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to ``account.box.com``, ``api.box.com``, and
``dl.boxcloud.com``) and returns plain dict/bytes projections of Box Content API
v2 REST responses; nothing vendor-typed escapes to callers (ADR-0004).

All API requests target ``https://api.box.com/2.0/...``. Content downloads follow
at most bounded HTTPS redirects strictly within the pinned Box download hosts
(``api.box.com``, ``dl.boxcloud.com``), re-entering the framework's guarded
transport on every hop, and stream under a hard byte cap so an oversized file
cannot exhaust worker memory or egress.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Pinned Box Content API v2 base URL.
API_BASE = "https://api.box.com/2.0"

# Hosts permitted as download redirect targets (mirrors oauth_spec allowed_hosts).
_DOWNLOAD_ALLOWED_HOSTS = frozenset({"api.box.com", "dl.boxcloud.com"})

# Bounded 429 / 202 retry posture.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0
_MAX_REDIRECT_HOPS = 2

# Pagination defaults and defensive ceiling.
_PAGE_LIMIT = 100
_MAX_PAGINATION_PAGES = 200

# Stream chunk size for bounded content downloads.
_STREAM_CHUNK_BYTES = 64 * 1024

# Field lists requested from Box Content API v2.
FOLDER_FIELDS = (
    "id,type,name,description,modified_at,item_status,parent,path_collection,"
    "owned_by,shared_link,has_collaborations,can_non_owners_invite"
)
FILE_FIELDS = (
    "id,type,name,description,size,sha1,modified_at,content_modified_at,"
    "item_status,parent,path_collection,owned_by,shared_link,has_collaborations,extension"
)
FOLDER_ITEM_FIELDS = (
    "id,type,name,description,size,modified_at,content_modified_at,"
    "item_status,parent,path_collection,owned_by,shared_link,has_collaborations,extension"
)
COLLABORATION_FIELDS = "id,type,accessible_by,role,status,expires_at,created_at,modified_at,item"
COMMENT_FIELDS = "id,type,message,created_at,modified_at,created_by,is_reply_comment"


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
                f"box api unreachable: {type(exc).__name__}",
                code="box_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("box events stream_position expired (HTTP 410)")
        if response.status_code >= 400:
            raise ConnectorError(
                f"box api returned {response.status_code}",
                code="box_api_error",
            )
        return response
    raise ConnectorError(
        f"box api returned {last_status}",
        code="box_rate_limited",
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
            "box api returned a non-JSON body",
            code="box_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "box api returned an unexpected shape",
            code="box_api_error",
        )
    return payload


async def _paginate_entries(
    http: httpx.AsyncClient,
    url: str,
    *,
    base_params: dict[str, str],
    use_marker: bool = False,
) -> list[dict[str, Any]]:
    """Collect ``entries`` across marker- or offset-paginated Box endpoints."""
    entries: list[dict[str, Any]] = []
    marker: str | None = None
    offset = 0
    for _ in range(_MAX_PAGINATION_PAGES):
        params: dict[str, str] = {**base_params, "limit": str(_PAGE_LIMIT)}
        if use_marker:
            params["usemarker"] = "true"
            if marker is not None:
                params["marker"] = marker
        elif offset > 0:
            params["offset"] = str(offset)
        payload = await _request_json(http, url, params=params)
        batch = payload.get("entries")
        if not isinstance(batch, list):
            return entries
        entries.extend(item for item in batch if isinstance(item, dict))

        next_marker = payload.get("next_marker")
        if isinstance(next_marker, str) and next_marker:
            marker = next_marker
            use_marker = True
            continue
        if use_marker:
            return entries

        total_count = payload.get("total_count")
        if not batch or not isinstance(total_count, int):
            return entries
        offset += len(batch)
        if offset >= total_count:
            return entries
    raise ConnectorError(
        "box pagination exceeded safety limit",
        code="box_api_error",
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


def _validate_download_redirect(location: str) -> str:
    """Verify a Box 302 download redirect stays strictly on pinned HTTPS hosts."""
    parsed = urlsplit(location)
    host = (parsed.hostname or "").casefold()
    if parsed.scheme != "https" or "@" in parsed.netloc or host not in _DOWNLOAD_ALLOWED_HOSTS:
        raise ConnectorError(
            "box content redirect targeted an unpinned host",
            code="box_api_error",
        )
    return location


async def _stream_capped(
    http: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
) -> bytes | None:
    """Stream one Box file download under ``max_bytes``; ``None`` = over cap."""
    current_url = url
    redirects = 0
    last_status = 0

    for attempt in range(_MAX_ATTEMPTS + _MAX_REDIRECT_HOPS):
        try:
            async with http.stream("GET", current_url) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    if redirects >= _MAX_REDIRECT_HOPS:
                        raise ConnectorError(
                            "box content download exceeded redirect limit",
                            code="box_api_error",
                        )
                    location = response.headers.get("Location", "")
                    current_url = _validate_download_redirect(location)
                    redirects += 1
                    continue
                if response.status_code in {202, 429}:
                    last_status = response.status_code
                    if attempt < _MAX_ATTEMPTS - 1:
                        await asyncio.sleep(_retry_after_seconds(response))
                    continue
                if response.status_code == 410:
                    raise CursorExpiredError("box resource gone (HTTP 410)")
                if response.status_code >= 400:
                    raise ConnectorError(
                        f"box api returned {response.status_code}",
                        code="box_api_error",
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
                f"box api unreachable: {type(exc).__name__}",
                code="box_unreachable",
            ) from exc

    raise ConnectorError(
        f"box api returned {last_status}",
        code="box_rate_limited" if last_status == 429 else "box_api_error",
    )


def normalize_collaboration(
    raw_entry: Mapping[str, Any],
    *,
    inherited: bool,
) -> dict[str, object]:
    """Normalize one Box REST collaboration into ``acl.map_acl``'s input shape.

    Box REST responses include ``"expires_at": null`` for permanent,
    non-expiring collaborations; omitting ``expires_at`` only when the Box REST
    JSON explicitly carries ``None`` preserves ADR-0019 §2's strict key-presence
    denial inside ``map_acl`` while admitting real non-expiring Box shares.
    Any non-``None`` ``expires_at`` (past, future, or empty string) is kept so
    ``map_acl`` denies it fail-closed.
    """
    normalized: dict[str, object] = {
        "role": raw_entry.get("role"),
        "inherited": inherited,
    }
    if "status" in raw_entry:
        normalized["status"] = raw_entry["status"]
    if "accessible_by" in raw_entry:
        normalized["accessible_by"] = raw_entry["accessible_by"]
    if "deleted" in raw_entry:
        normalized["deleted"] = raw_entry["deleted"]
    if "revoked" in raw_entry:
        normalized["revoked"] = raw_entry["revoked"]
    if "view" in raw_entry:
        normalized["view"] = raw_entry["view"]
    if "expirationTime" in raw_entry:
        normalized["expirationTime"] = raw_entry["expirationTime"]
    if "expires_at" in raw_entry and raw_entry["expires_at"] is not None:
        normalized["expires_at"] = raw_entry["expires_at"]
    return normalized


async def fetch_me_email(http: httpx.AsyncClient) -> str | None:
    """Authenticated Box account email via ``GET /2.0/users/me``, or ``None``."""
    payload = await _request_json(
        http,
        f"{API_BASE}/users/me",
        params={"fields": "id,name,login"},
    )
    login = payload.get("login")
    return login if isinstance(login, str) and login else None


async def get_current_stream_position(http: httpx.AsyncClient) -> str:
    """Capture the Box ``/2.0/events`` baseline ``stream_position`` BEFORE sync."""
    payload = await _request_json(
        http,
        f"{API_BASE}/events",
        params={"stream_type": "all", "stream_position": "now"},
    )
    pos = payload.get("next_stream_position")
    if isinstance(pos, int) and not isinstance(pos, bool):
        return str(pos)
    if isinstance(pos, str) and pos:
        return pos
    raise ConnectorError(
        "box api returned no next_stream_position",
        code="box_api_error",
    )


async def get_events_page(
    http: httpx.AsyncClient,
    *,
    stream_position: str,
    limit: int = _PAGE_LIMIT,
) -> dict[str, Any]:
    """Fetch ONE page of Box user events from ``stream_position``."""
    return await _request_json(
        http,
        f"{API_BASE}/events",
        params={
            "stream_type": "all",
            "stream_position": stream_position,
            "limit": str(limit),
        },
    )


async def get_folder(http: httpx.AsyncClient, folder_id: str) -> dict[str, Any]:
    """Fetch one Box folder's metadata."""
    safe_id = quote(folder_id, safe="")
    return await _request_json(
        http,
        f"{API_BASE}/folders/{safe_id}",
        params={"fields": FOLDER_FIELDS},
    )


async def list_folder_items(http: httpx.AsyncClient, folder_id: str) -> list[dict[str, Any]]:
    """List all immediate items (subfolders + files) inside ``folder_id``."""
    safe_id = quote(folder_id, safe="")
    return await _paginate_entries(
        http,
        f"{API_BASE}/folders/{safe_id}/items",
        base_params={"fields": FOLDER_ITEM_FIELDS},
        use_marker=True,
    )


async def get_file(http: httpx.AsyncClient, file_id: str) -> dict[str, Any]:
    """Fetch one Box file's metadata."""
    safe_id = quote(file_id, safe="")
    return await _request_json(
        http,
        f"{API_BASE}/files/{safe_id}",
        params={"fields": FILE_FIELDS},
    )


async def list_file_collaborations(http: httpx.AsyncClient, file_id: str) -> list[dict[str, Any]]:
    """List direct collaborations on ``file_id``."""
    safe_id = quote(file_id, safe="")
    return await _paginate_entries(
        http,
        f"{API_BASE}/files/{safe_id}/collaborations",
        base_params={"fields": COLLABORATION_FIELDS},
        use_marker=True,
    )


async def list_folder_collaborations(
    http: httpx.AsyncClient, folder_id: str
) -> list[dict[str, Any]]:
    """List collaborations on ``folder_id`` (which waterfall to descendants)."""
    safe_id = quote(folder_id, safe="")
    return await _paginate_entries(
        http,
        f"{API_BASE}/folders/{safe_id}/collaborations",
        base_params={"fields": COLLABORATION_FIELDS},
        use_marker=True,
    )


async def list_file_comments(http: httpx.AsyncClient, file_id: str) -> list[dict[str, Any]]:
    """List comments on ``file_id``."""
    safe_id = quote(file_id, safe="")
    return await _paginate_entries(
        http,
        f"{API_BASE}/files/{safe_id}/comments",
        base_params={"fields": COMMENT_FIELDS},
        use_marker=False,
    )


async def list_file_metadata(http: httpx.AsyncClient, file_id: str) -> list[dict[str, Any]]:
    """List custom metadata template instances attached to ``file_id``."""
    safe_id = quote(file_id, safe="")
    payload = await _request_json(http, f"{API_BASE}/files/{safe_id}/metadata")
    entries = payload.get("entries")
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


async def download_file_content(
    http: httpx.AsyncClient,
    file_id: str,
    *,
    max_bytes: int,
) -> bytes | None:
    """Stream one Box file's content under ``max_bytes``; ``None`` = over cap."""
    safe_id = quote(file_id, safe="")
    return await _stream_capped(
        http,
        f"{API_BASE}/files/{safe_id}/content",
        max_bytes=max_bytes,
    )


__all__ = (
    "API_BASE",
    "COLLABORATION_FIELDS",
    "COMMENT_FIELDS",
    "FILE_FIELDS",
    "FOLDER_FIELDS",
    "FOLDER_ITEM_FIELDS",
    "download_file_content",
    "fetch_me_email",
    "get_current_stream_position",
    "get_events_page",
    "get_file",
    "get_folder",
    "list_file_collaborations",
    "list_file_comments",
    "list_file_metadata",
    "list_folder_collaborations",
    "list_folder_items",
    "normalize_collaboration",
)
