"""Thin Asana REST API v1.0 helpers — plain httpx, no vendor SDK (ADR-0019 §4/§5).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to ``app.asana.com``) and returns plain
dict/bytes projections of Asana's REST v1.0 responses; nothing vendor-typed
escapes to callers (ADR-0004).

All requests target ``https://app.asana.com/api/1.0/...``:

* ``GET /users/me`` — post-exchange identity & health probe;
* ``GET /workspaces/{workspace_gid}`` & ``/workspaces/{workspace_gid}/projects`` —
  workspace & project discovery;
* ``GET /projects/{project_gid}`` & ``/projects/{project_gid}/project_memberships`` —
  project metadata & authoritative ACL memberships;
* ``GET /projects/{project_gid}/tasks`` & ``GET /tasks/{task_gid}`` —
  task enumeration (full or ``modified_since``) & single-task refresh;
* ``GET /tasks/{task_gid}/stories`` & ``GET /tasks/{task_gid}/attachments`` —
  task comments/stories & attachments;
* ``GET /events?resource={gid}[&sync={token}]`` — incremental sync token
  bootstrap (HTTP 412 handshake) and event replay (HTTP 412 expiry →
  :class:`CursorExpiredError`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Pinned Asana host & REST v1.0 base URL.
ASANA_HOST = "app.asana.com"
API_BASE = "https://app.asana.com/api/1.0"

# Bounded 429 handling: attempts and ceiling on a server-suggested wait.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Page size for Asana offset-paginated list endpoints.
_PAGE_LIMIT = 100

# Defensive ceiling on pagination loops.
_MAX_PAGINATION_PAGES = 200

# Stream chunk size for bounded attachment downloads.
_STREAM_CHUNK_BYTES = 64 * 1024

# Requested opt_fields sets for Asana REST v1.0 endpoints.
PROJECT_OPT_FIELDS = (
    "gid,name,notes,public,privacy_setting,archived,permalink_url,modified_at,"
    "workspace.gid,workspace.name,team.gid,team.name,"
    "owner.gid,owner.name,owner.email,members.gid,members.name,members.email"
)
MEMBERSHIP_OPT_FIELDS = (
    "gid,member.gid,member.name,member.email,member.resource_type,"
    "user.gid,user.name,user.email,access_level,write_access"
)
TASK_OPT_FIELDS = (
    "gid,name,notes,html_notes,completed,completed_at,due_on,due_at,modified_at,"
    "permalink_url,resource_subtype,assignee.gid,assignee.name,assignee.email,"
    "followers.gid,followers.name,followers.email,projects.gid,projects.name,"
    "memberships.section.name,memberships.project.gid,tags.name,"
    "custom_fields.name,custom_fields.display_value,num_subtasks"
)
STORY_OPT_FIELDS = (
    "gid,resource_subtype,type,text,created_at," "created_by.gid,created_by.name,created_by.email"
)
ATTACHMENT_OPT_FIELDS = (
    "gid,name,resource_subtype,download_url,permanent_url,view_url,host,size,created_at"
)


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
    allow_statuses: frozenset[int] | None = None,
) -> httpx.Response:
    """One guarded GET with bounded 429 backoff; typed errors, never vendor ones."""
    allowed = allow_statuses if allow_statuses is not None else frozenset()
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, params=params)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"asana api unreachable: {type(exc).__name__}",
                code="asana_unreachable",
            ) from exc
        if response.status_code in allowed:
            return response
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code in {410, 412}:
            raise CursorExpiredError(f"asana sync cursor expired (HTTP {response.status_code})")
        if response.status_code >= 400:
            raise ConnectorError(
                f"asana api returned {response.status_code}",
                code="asana_api_error",
            )
        return response
    raise ConnectorError(
        f"asana api returned {last_status}",
        code="asana_rate_limited",
    )


def _parse_json_dict(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "asana api returned a non-JSON body",
            code="asana_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "asana api returned an unexpected shape",
            code="asana_api_error",
        )
    return payload


async def _request_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    response = await _request(http, url, params=params)
    return _parse_json_dict(response)


async def _paginate_data(
    http: httpx.AsyncClient,
    url: str,
    *,
    base_params: dict[str, str],
) -> list[dict[str, Any]]:
    """Collect all ``data`` dicts across Asana offset-paginated responses."""
    items: list[dict[str, Any]] = []
    offset: str | None = None
    seen_offsets: set[str] = set()

    for _ in range(_MAX_PAGINATION_PAGES):
        params = {**base_params, "limit": str(_PAGE_LIMIT)}
        if offset is not None:
            params["offset"] = offset
        payload = await _request_json(http, url, params=params)
        batch = payload.get("data")
        if not isinstance(batch, list):
            return items
        items.extend(entry for entry in batch if isinstance(entry, dict))

        next_page = payload.get("next_page")
        if not isinstance(next_page, Mapping):
            return items
        next_offset = next_page.get("offset")
        if not isinstance(next_offset, str) or not next_offset:
            return items
        if next_offset in seen_offsets:
            raise ConnectorError(
                "asana pagination returned a repeated offset",
                code="asana_api_error",
            )
        seen_offsets.add(next_offset)
        offset = next_offset

    raise ConnectorError(
        "asana pagination exceeded safety limit",
        code="asana_api_error",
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


def is_pinned_asana_url(url: str) -> bool:
    """True iff ``url`` is an ``https://app.asana.com/...`` URL without userinfo."""
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and (parsed.hostname or "").casefold() == ASANA_HOST
        and "@" not in parsed.netloc
    )


async def _stream_capped(
    http: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
) -> bytes | None:
    """Stream one guarded GET under ``max_bytes``; ``None`` = over cap."""
    if not is_pinned_asana_url(url):
        return None
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            async with http.stream("GET", url) as response:
                if response.status_code == 429:
                    last_status = 429
                    if attempt < _MAX_ATTEMPTS - 1:
                        await asyncio.sleep(_retry_after_seconds(response))
                    continue
                if response.status_code in {410, 412}:
                    raise CursorExpiredError(
                        f"asana sync cursor expired (HTTP {response.status_code})"
                    )
                if response.status_code >= 400:
                    raise ConnectorError(
                        f"asana api returned {response.status_code}",
                        code="asana_api_error",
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
                f"asana api unreachable: {type(exc).__name__}",
                code="asana_unreachable",
            ) from exc
    raise ConnectorError(
        f"asana api returned {last_status}",
        code="asana_rate_limited",
    )


async def fetch_me_email(http: httpx.AsyncClient) -> str | None:
    """Authenticated Asana account email via ``GET /users/me``, or ``None``."""
    payload = await _request_json(
        http,
        f"{API_BASE}/users/me",
        params={"opt_fields": "gid,name,email"},
    )
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return None
    email = data.get("email")
    return email if isinstance(email, str) and email else None


async def get_workspace(http: httpx.AsyncClient, workspace_gid: str) -> dict[str, Any]:
    """Fetch workspace metadata."""
    safe_gid = quote(workspace_gid, safe="")
    payload = await _request_json(
        http,
        f"{API_BASE}/workspaces/{safe_gid}",
        params={"opt_fields": "gid,name,is_organization"},
    )
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ConnectorError(
            "asana workspace response missing data object",
            code="asana_api_error",
        )
    return data


async def list_workspace_projects(
    http: httpx.AsyncClient, workspace_gid: str
) -> list[dict[str, Any]]:
    """Paginate all non-archived projects in ``workspace_gid``."""
    safe_gid = quote(workspace_gid, safe="")
    return await _paginate_data(
        http,
        f"{API_BASE}/workspaces/{safe_gid}/projects",
        base_params={"archived": "false", "opt_fields": PROJECT_OPT_FIELDS},
    )


async def get_project(http: httpx.AsyncClient, project_gid: str) -> dict[str, Any]:
    """Fetch one Asana project with visibility and member metadata."""
    safe_gid = quote(project_gid, safe="")
    payload = await _request_json(
        http,
        f"{API_BASE}/projects/{safe_gid}",
        params={"opt_fields": PROJECT_OPT_FIELDS},
    )
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ConnectorError(
            "asana project response missing data object",
            code="asana_api_error",
        )
    return data


async def get_project_or_none(http: httpx.AsyncClient, project_gid: str) -> dict[str, Any] | None:
    """Fetch one project, returning ``None`` when Asana answers HTTP 404."""
    safe_gid = quote(project_gid, safe="")
    response = await _request(
        http,
        f"{API_BASE}/projects/{safe_gid}",
        params={"opt_fields": PROJECT_OPT_FIELDS},
        allow_statuses=frozenset({404}),
    )
    if response.status_code == 404:
        return None
    payload = _parse_json_dict(response)
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ConnectorError(
            "asana project response missing data object",
            code="asana_api_error",
        )
    return data


async def list_project_memberships(
    http: httpx.AsyncClient, project_gid: str
) -> list[dict[str, Any]]:
    """Fetch authoritative project memberships for ``project_gid``."""
    safe_gid = quote(project_gid, safe="")
    return await _paginate_data(
        http,
        f"{API_BASE}/projects/{safe_gid}/project_memberships",
        base_params={"opt_fields": MEMBERSHIP_OPT_FIELDS},
    )


async def list_project_tasks(
    http: httpx.AsyncClient,
    project_gid: str,
    *,
    modified_since: str | None = None,
) -> list[dict[str, Any]]:
    """Paginate tasks in ``project_gid`` (optionally filtered by ``modified_since``)."""
    safe_gid = quote(project_gid, safe="")
    params: dict[str, str] = {"opt_fields": TASK_OPT_FIELDS}
    if modified_since is not None:
        params["modified_since"] = modified_since
    return await _paginate_data(
        http,
        f"{API_BASE}/projects/{safe_gid}/tasks",
        base_params=params,
    )


async def list_project_task_gids(http: httpx.AsyncClient, project_gid: str) -> list[str]:
    """Lightweight task-GID listing for deleted-task reconciliation."""
    safe_gid = quote(project_gid, safe="")
    rows = await _paginate_data(
        http,
        f"{API_BASE}/projects/{safe_gid}/tasks",
        base_params={"opt_fields": "gid"},
    )
    gids: list[str] = []
    for row in rows:
        gid = row.get("gid")
        if isinstance(gid, str) and gid:
            gids.append(gid)
    return gids


async def get_task_or_none(http: httpx.AsyncClient, task_gid: str) -> dict[str, Any] | None:
    """Fetch one task, returning ``None`` when Asana answers HTTP 404 (deleted)."""
    safe_gid = quote(task_gid, safe="")
    response = await _request(
        http,
        f"{API_BASE}/tasks/{safe_gid}",
        params={"opt_fields": TASK_OPT_FIELDS},
        allow_statuses=frozenset({404}),
    )
    if response.status_code == 404:
        return None
    payload = _parse_json_dict(response)
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ConnectorError(
            "asana task response missing data object",
            code="asana_api_error",
        )
    return data


async def list_task_stories(http: httpx.AsyncClient, task_gid: str) -> list[dict[str, Any]]:
    """Paginate stories (comments/activity) for ``task_gid``."""
    safe_gid = quote(task_gid, safe="")
    return await _paginate_data(
        http,
        f"{API_BASE}/tasks/{safe_gid}/stories",
        base_params={"opt_fields": STORY_OPT_FIELDS},
    )


async def list_task_attachments(http: httpx.AsyncClient, task_gid: str) -> list[dict[str, Any]]:
    """Paginate attachments belonging to ``task_gid``."""
    safe_gid = quote(task_gid, safe="")
    return await _paginate_data(
        http,
        f"{API_BASE}/tasks/{safe_gid}/attachments",
        base_params={"opt_fields": ATTACHMENT_OPT_FIELDS},
    )


async def download_attachment(
    http: httpx.AsyncClient,
    download_url: str,
    *,
    max_bytes: int,
) -> bytes | None:
    """Download one Asana-hosted attachment under ``max_bytes``; ``None`` = skipped/over cap."""
    return await _stream_capped(http, download_url, max_bytes=max_bytes)


async def get_initial_sync_token(http: httpx.AsyncClient, resource_gid: str) -> str:
    """Bootstrap an Asana ``/events`` sync token for ``resource_gid``.

    Per Asana's Events API specification, calling ``GET /events?resource=<gid>``
    without a ``sync`` parameter returns HTTP 412 with a fresh ``sync`` token in
    the JSON body (some doubles may also return HTTP 200 with ``sync``).
    """
    response = await _request(
        http,
        f"{API_BASE}/events",
        params={"resource": resource_gid},
        allow_statuses=frozenset({412}),
    )
    payload = _parse_json_dict(response)
    token = payload.get("sync")
    if not isinstance(token, str) or not token:
        raise ConnectorError(
            "asana events handshake returned no sync token",
            code="asana_api_error",
        )
    return token


async def get_events(
    http: httpx.AsyncClient,
    resource_gid: str,
    *,
    sync_token: str,
) -> dict[str, Any]:
    """Fetch one page of incremental Asana events for ``resource_gid``.

    HTTP 412 (expired/invalid sync token) raises :class:`CursorExpiredError` so
    the framework clears ``sync_cursor`` and falls back to a full resync.
    """
    payload = await _request_json(
        http,
        f"{API_BASE}/events",
        params={"resource": resource_gid, "sync": sync_token},
    )
    next_token = payload.get("sync")
    if not isinstance(next_token, str) or not next_token:
        raise ConnectorError(
            "asana events response missing next sync token",
            code="asana_api_error",
        )
    return payload


__all__ = (
    "API_BASE",
    "ASANA_HOST",
    "ATTACHMENT_OPT_FIELDS",
    "MEMBERSHIP_OPT_FIELDS",
    "PROJECT_OPT_FIELDS",
    "STORY_OPT_FIELDS",
    "TASK_OPT_FIELDS",
    "download_attachment",
    "fetch_me_email",
    "get_events",
    "get_initial_sync_token",
    "get_project",
    "get_project_or_none",
    "get_task_or_none",
    "get_workspace",
    "is_pinned_asana_url",
    "list_project_memberships",
    "list_project_task_gids",
    "list_project_tasks",
    "list_task_attachments",
    "list_task_stories",
    "list_workspace_projects",
)
