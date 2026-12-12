"""Thin Confluence Cloud REST helpers — plain httpx, no vendor SDK (ADR-0019 §4/§5).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to the connector's fixed allowlist) and
returns plain dict/bytes projections of Confluence Cloud's versioned REST
responses; nothing vendor-typed escapes to callers (ADR-0004).

All requests target ``https://api.atlassian.com`` (OAuth 2.0 3LO API gateway):

* ``GET https://api.atlassian.com/me`` — post-exchange identity & health probe;
* ``GET https://api.atlassian.com/ex/confluence/{cloud_id}/wiki/rest/api/...`` —
  spaces, pages, descendants, comments, attachments, read restrictions, and CQL
  incremental search.

No user-supplied URL is ever dialled: every request target is built here from
validated ``cloud_id``, ``space_key``, and provider content ids, so a request
leaving the pinned host set is impossible by construction.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Pinned Atlassian OAuth 2.0 3LO API gateway host.
API_HOST_BASE = "https://api.atlassian.com"

# Bounded 429 handling: attempts and ceiling on a server-suggested wait.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Page size for paginated Confluence REST listings.
_PAGE_LIMIT = 50

# Upper bound on paginated pages per single API list call (defensive guard
# against a misbehaving server looping pagination forever).
_MAX_PAGINATION_PAGES = 200

# Stream chunk size for bounded attachment downloads.
_STREAM_CHUNK_BYTES = 64 * 1024

# Page expand list for full enumeration & CQL search.
PAGE_EXPAND = "body.storage,version,ancestors,space"


def _wiki_api_base(cloud_id: str) -> str:
    safe_cloud = quote(cloud_id, safe="")
    return f"{API_HOST_BASE}/ex/confluence/{safe_cloud}/wiki/rest/api"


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
                f"confluence api unreachable: {type(exc).__name__}",
                code="confluence_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("confluence sync cursor expired (HTTP 410)")
        if response.status_code >= 400:
            raise ConnectorError(
                f"confluence api returned {response.status_code}",
                code="confluence_api_error",
            )
        return response
    raise ConnectorError(
        f"confluence api returned {last_status}",
        code="confluence_rate_limited",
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
            "confluence api returned a non-JSON body",
            code="confluence_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "confluence api returned an unexpected shape",
            code="confluence_api_error",
        )
    return payload


def _has_more_results(payload: Mapping[str, Any], *, batch_len: int, limit: int) -> bool:
    """True when a Confluence paginated response has another page."""
    if batch_len == 0:
        return False
    links = payload.get("_links")
    if isinstance(links, Mapping):
        next_link = links.get("next")
        if isinstance(next_link, str) and next_link:
            return True
        if "next" in links:
            return False
    size = payload.get("size")
    if isinstance(size, int) and size < limit:
        return False
    return False


async def _paginate_results(
    http: httpx.AsyncClient,
    url: str,
    *,
    base_params: dict[str, str],
) -> list[dict[str, Any]]:
    """Collect all ``results`` entries across offset-paginated Confluence responses."""
    items: list[dict[str, Any]] = []
    start = 0
    for _ in range(_MAX_PAGINATION_PAGES):
        params = {**base_params, "limit": str(_PAGE_LIMIT), "start": str(start)}
        payload = await _request_json(http, url, params=params)
        batch = payload.get("results")
        if not isinstance(batch, list):
            return items
        dicts = [entry for entry in batch if isinstance(entry, dict)]
        items.extend(dicts)
        if not _has_more_results(payload, batch_len=len(batch), limit=_PAGE_LIMIT):
            return items
        start += len(batch)
    raise ConnectorError(
        "confluence pagination exceeded safety limit",
        code="confluence_api_error",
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
                    raise CursorExpiredError("confluence sync cursor expired (HTTP 410)")
                if response.status_code >= 400:
                    raise ConnectorError(
                        f"confluence api returned {response.status_code}",
                        code="confluence_api_error",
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
                f"confluence api unreachable: {type(exc).__name__}",
                code="confluence_unreachable",
            ) from exc
    raise ConnectorError(
        f"confluence api returned {last_status}",
        code="confluence_rate_limited",
    )


def normalize_space_permissions(raw_permissions: object) -> list[dict[str, object]]:
    """Normalize Confluence REST space permissions into ``acl.map_acl``'s shape.

    Accepts both Confluence Cloud REST v1 ``{subjects: {user, group},
    anonymousAccess, operation: {operation, targetType}}`` entries and already
    normalized ``{subject: {...}, operation: {key, targetType}}`` entries.
    """
    if not isinstance(raw_permissions, list):
        return []
    normalized: list[dict[str, object]] = []
    for perm in raw_permissions:
        if not isinstance(perm, Mapping):
            continue
        # Already in canonical {subject, operation} form.
        if "subject" in perm and "operation" in perm:
            normalized.append(dict(perm))
            continue

        raw_op = perm.get("operation")
        if not isinstance(raw_op, Mapping):
            continue
        op_key = raw_op.get("operation") or raw_op.get("key")
        target = raw_op.get("targetType")
        operation_dict: dict[str, object] = {
            "key": op_key,
            "targetType": target,
        }
        common_flags: dict[str, object] = {}
        for flag in ("deleted", "expirationTime", "view"):
            if flag in perm:
                common_flags[flag] = perm[flag]

        if perm.get("anonymousAccess") is True:
            normalized.append(
                {
                    "subject": {"type": "anonymous"},
                    "operation": operation_dict,
                    **common_flags,
                }
            )
            continue

        subjects = perm.get("subjects")
        if not isinstance(subjects, Mapping):
            continue

        user_bucket = subjects.get("user")
        if isinstance(user_bucket, Mapping):
            users = user_bucket.get("results")
            if isinstance(users, list):
                for user in users:
                    if not isinstance(user, Mapping):
                        continue
                    subject_dict: dict[str, object] = {
                        "type": "user",
                        "email": user.get("email"),
                    }
                    for flag in ("deleted", "expirationTime", "view"):
                        if flag in user:
                            subject_dict[flag] = user[flag]
                    normalized.append(
                        {
                            "subject": subject_dict,
                            "operation": operation_dict,
                            **common_flags,
                        }
                    )

        group_bucket = subjects.get("group")
        if isinstance(group_bucket, Mapping):
            groups = group_bucket.get("results")
            if isinstance(groups, list):
                for group in groups:
                    if not isinstance(group, Mapping):
                        continue
                    normalized.append(
                        {
                            "subject": {"type": "group", "name": group.get("name")},
                            "operation": operation_dict,
                            **common_flags,
                        }
                    )
    return normalized


async def fetch_me_email(http: httpx.AsyncClient) -> str | None:
    """Authenticated Atlassian account email via ``GET /me``, or ``None``."""
    payload = await _request_json(http, f"{API_HOST_BASE}/me")
    email = payload.get("email")
    return email if isinstance(email, str) and email else None


async def get_space(http: httpx.AsyncClient, *, cloud_id: str, space_key: str) -> dict[str, Any]:
    """Fetch a Confluence space including its permissions and ``_links``."""
    safe_space = quote(space_key, safe="")
    return await _request_json(
        http,
        f"{_wiki_api_base(cloud_id)}/space/{safe_space}",
        params={"expand": "permissions,homepage"},
    )


async def list_space_pages(
    http: httpx.AsyncClient, *, cloud_id: str, space_key: str
) -> list[dict[str, Any]]:
    """Paginate all current pages in ``space_key``."""
    safe_space = quote(space_key, safe="")
    return await _paginate_results(
        http,
        f"{_wiki_api_base(cloud_id)}/space/{safe_space}/content/page",
        base_params={"expand": PAGE_EXPAND, "status": "current"},
    )


async def get_page(http: httpx.AsyncClient, *, cloud_id: str, page_id: str) -> dict[str, Any]:
    """Fetch one page with body, version, ancestors, and space metadata."""
    safe_id = quote(page_id, safe="")
    return await _request_json(
        http,
        f"{_wiki_api_base(cloud_id)}/content/{safe_id}",
        params={"expand": PAGE_EXPAND},
    )


async def get_read_restrictions(
    http: httpx.AsyncClient, *, cloud_id: str, content_id: str
) -> dict[str, Any]:
    """Fetch a page's authoritative ``read`` restriction layer (paginated)."""
    safe_id = quote(content_id, safe="")
    url = f"{_wiki_api_base(cloud_id)}/content/{safe_id}/restriction/byOperation/read"
    users: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    start = 0
    incomplete = False

    for _ in range(_MAX_PAGINATION_PAGES):
        payload = await _request_json(
            http,
            url,
            params={
                "expand": "restrictions.user,restrictions.group",
                "limit": str(_PAGE_LIMIT),
                "start": str(start),
            },
        )
        restrictions = payload.get("restrictions")
        if not isinstance(restrictions, Mapping):
            return {"operation": "read", "restrictions": {}, "incomplete": True}
        user_bucket = restrictions.get("user")
        group_bucket = restrictions.get("group")

        raw_users = user_bucket.get("results") if isinstance(user_bucket, Mapping) else None
        raw_groups = group_bucket.get("results") if isinstance(group_bucket, Mapping) else None
        user_batch: list[Any] = raw_users if isinstance(raw_users, list) else []
        group_batch: list[Any] = raw_groups if isinstance(raw_groups, list) else []
        users.extend(u for u in user_batch if isinstance(u, dict))
        groups.extend(g for g in group_batch if isinstance(g, dict))

        more_users = isinstance(user_bucket, Mapping) and _has_more_results(
            user_bucket, batch_len=len(user_batch), limit=_PAGE_LIMIT
        )
        more_groups = isinstance(group_bucket, Mapping) and _has_more_results(
            group_bucket, batch_len=len(group_batch), limit=_PAGE_LIMIT
        )
        if not (more_users or more_groups):
            return {
                "operation": str(payload.get("operation", "read")),
                "restrictions": {
                    "user": {"results": users, "size": len(users)},
                    "group": {"results": groups, "size": len(groups)},
                },
                "incomplete": incomplete,
            }
        step = max(len(user_batch), len(group_batch))
        if step == 0:
            incomplete = True
            break
        start += step

    return {
        "operation": "read",
        "restrictions": {
            "user": {"results": users, "size": len(users)},
            "group": {"results": groups, "size": len(groups)},
        },
        "incomplete": True,
    }


async def list_descendant_pages(
    http: httpx.AsyncClient, *, cloud_id: str, page_id: str
) -> list[dict[str, Any]]:
    """List descendant pages under ``page_id`` (for parent-restriction cascades)."""
    safe_id = quote(page_id, safe="")
    return await _paginate_results(
        http,
        f"{_wiki_api_base(cloud_id)}/content/{safe_id}/descendant/page",
        base_params={"expand": PAGE_EXPAND},
    )


async def list_page_attachments(
    http: httpx.AsyncClient, *, cloud_id: str, page_id: str
) -> list[dict[str, Any]]:
    """List attachments belonging to ``page_id``."""
    safe_id = quote(page_id, safe="")
    return await _paginate_results(
        http,
        f"{_wiki_api_base(cloud_id)}/content/{safe_id}/child/attachment",
        base_params={"expand": "version,metadata"},
    )


async def download_attachment(
    http: httpx.AsyncClient,
    *,
    cloud_id: str,
    page_id: str,
    attachment_id: str,
    max_bytes: int,
) -> bytes | None:
    """Download one attachment's bytes under ``max_bytes``; ``None`` = over cap."""
    safe_page = quote(page_id, safe="")
    safe_att = quote(attachment_id, safe="")
    return await _stream_capped(
        http,
        f"{_wiki_api_base(cloud_id)}/content/{safe_page}/child/attachment/{safe_att}/download",
        max_bytes=max_bytes,
    )


async def list_page_comments(
    http: httpx.AsyncClient, *, cloud_id: str, page_id: str
) -> list[dict[str, Any]]:
    """List footer/inline comments on ``page_id``."""
    safe_id = quote(page_id, safe="")
    return await _paginate_results(
        http,
        f"{_wiki_api_base(cloud_id)}/content/{safe_id}/child/comment",
        base_params={"expand": "body.storage,version"},
    )


async def search_cql_page(
    http: httpx.AsyncClient,
    *,
    cloud_id: str,
    cql: str,
    start: int = 0,
    limit: int = _PAGE_LIMIT,
) -> dict[str, Any]:
    """Execute one page of a Confluence CQL content search."""
    return await _request_json(
        http,
        f"{_wiki_api_base(cloud_id)}/content/search",
        params={
            "cql": cql,
            "cqlcontext": '{"contentStatuses":["current","trashed","archived"]}',
            "expand": PAGE_EXPAND,
            "start": str(start),
            "limit": str(limit),
        },
    )


__all__ = (
    "API_HOST_BASE",
    "PAGE_EXPAND",
    "download_attachment",
    "fetch_me_email",
    "get_page",
    "get_read_restrictions",
    "get_space",
    "list_descendant_pages",
    "list_page_attachments",
    "list_page_comments",
    "list_space_pages",
    "normalize_space_permissions",
    "search_cql_page",
)
