"""Thin GitLab REST v4 API helpers — plain httpx, no vendor SDK (ADR-0019 §4/§5).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to ``gitlab.com``) and returns plain
dict/list/bytes projections of GitLab's REST v4 responses; nothing vendor-typed
escapes to callers (ADR-0004).

All requests target ``https://gitlab.com/api/v4/...``:

* ``GET /api/v4/user`` — post-exchange identity & health probe;
* ``GET /api/v4/groups/{id}/projects`` — subgroup/project discovery;
* ``GET /api/v4/projects/{id}`` — project metadata & visibility;
* ``GET /api/v4/projects/{id}/members/all`` — direct + inherited project/group members;
* ``GET /api/v4/projects/{id}/repository/tree`` & ``.../files/{path}/raw`` — repo docs;
* ``GET /api/v4/projects/{id}/repository/commits`` — incremental commit detection;
* ``GET /api/v4/projects/{id}/issues`` & ``.../notes`` — issues & comments;
* ``GET /api/v4/projects/{id}/merge_requests`` & ``.../notes`` — MRs & comments;
* ``GET /api/v4/projects/{id}/wikis`` — project wiki pages.

No user-supplied URL is ever dialled: every request URL is constructed here from
validated project/group refs and provider ids against the pinned host.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Pinned GitLab SaaS host and REST v4 base URL.
GITLAB_HOST = "gitlab.com"
API_BASE = "https://gitlab.com/api/v4"

# Bounded 429 handling: attempts and ceiling on server-suggested wait.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Page size and defensive pagination cap for GitLab REST v4 list calls.
_PER_PAGE = 100
_MAX_PAGINATION_PAGES = 200

# Stream chunk size for bounded repository file downloads.
_STREAM_CHUNK_BYTES = 64 * 1024


def _encode_ref(ref: str | int) -> str:
    return quote(str(ref), safe="")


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
    allow_not_found: bool = False,
) -> httpx.Response | None:
    """One guarded GET with bounded 429 backoff; typed errors, never vendor ones."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, params=params)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"gitlab api unreachable: {type(exc).__name__}",
                code="gitlab_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("gitlab sync cursor expired (HTTP 410)")
        if response.status_code == 404 and allow_not_found:
            return None
        if response.status_code >= 400:
            raise ConnectorError(
                f"gitlab api returned {response.status_code}",
                code="gitlab_api_error",
            )
        return response
    raise ConnectorError(
        f"gitlab api returned {last_status}",
        code="gitlab_rate_limited",
    )


async def _request_json_object(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    allow_not_found: bool = False,
) -> dict[str, Any] | None:
    response = await _request(http, url, params=params, allow_not_found=allow_not_found)
    if response is None:
        return None
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "gitlab api returned a non-JSON body",
            code="gitlab_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "gitlab api returned an unexpected shape",
            code="gitlab_api_error",
        )
    return payload


async def _paginate_list(
    http: httpx.AsyncClient,
    url: str,
    *,
    base_params: dict[str, str] | None = None,
    allow_not_found: bool = False,
) -> list[dict[str, Any]]:
    """Collect all dict items across GitLab REST v4 ``x-next-page`` pagination."""
    items: list[dict[str, Any]] = []
    page = "1"
    extra = base_params or {}
    for _ in range(_MAX_PAGINATION_PAGES):
        params = {**extra, "per_page": str(_PER_PAGE), "page": page}
        response = await _request(http, url, params=params, allow_not_found=allow_not_found)
        if response is None:
            return items
        try:
            payload = response.json()
        except ValueError as exc:
            raise ConnectorError(
                "gitlab api returned a non-JSON body",
                code="gitlab_api_error",
            ) from exc
        if not isinstance(payload, list):
            raise ConnectorError(
                "gitlab api returned an unexpected list shape",
                code="gitlab_api_error",
            )
        items.extend(entry for entry in payload if isinstance(entry, dict))
        next_page = response.headers.get("x-next-page", "").strip()
        if not next_page or next_page == page:
            return items
        page = next_page
    raise ConnectorError(
        "gitlab pagination exceeded safety limit",
        code="gitlab_api_error",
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
    params: dict[str, str] | None = None,
    max_bytes: int,
    allow_not_found: bool = False,
) -> bytes | None:
    """Stream one guarded GET under ``max_bytes``; ``None`` = over cap or 404."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            async with http.stream("GET", url, params=params) as response:
                if response.status_code == 429:
                    last_status = 429
                    if attempt < _MAX_ATTEMPTS - 1:
                        await asyncio.sleep(_retry_after_seconds(response))
                    continue
                if response.status_code == 410:
                    raise CursorExpiredError("gitlab sync cursor expired (HTTP 410)")
                if response.status_code == 404 and allow_not_found:
                    return None
                if response.status_code >= 400:
                    raise ConnectorError(
                        f"gitlab api returned {response.status_code}",
                        code="gitlab_api_error",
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
                f"gitlab api unreachable: {type(exc).__name__}",
                code="gitlab_unreachable",
            ) from exc
    raise ConnectorError(
        f"gitlab api returned {last_status}",
        code="gitlab_rate_limited",
    )


def normalize_project_members(raw_members: object) -> list[dict[str, object]]:
    """Normalize GitLab ``/members/all`` entries into ``acl.map_acl``'s shape."""
    if not isinstance(raw_members, list):
        return []
    normalized: list[dict[str, object]] = []
    for member in raw_members:
        if not isinstance(member, Mapping):
            continue
        email = member.get("email")
        if not isinstance(email, str) or not email:
            public_email = member.get("public_email")
            email = public_email if isinstance(public_email, str) and public_email else None
        entry: dict[str, object] = {
            "type": member.get("type", "user"),
            "email": email,
            "access_level": member.get("access_level"),
            "state": member.get("state"),
            "expires_at": member.get("expires_at"),
        }
        if "inherited" in member:
            entry["inherited"] = member["inherited"]
        if "membership_type" in member:
            entry["membership_type"] = member["membership_type"]
        if "bot" in member:
            entry["bot"] = member["bot"]
        if "deleted" in member:
            entry["deleted"] = member["deleted"]
        if "expirationTime" in member:
            entry["expirationTime"] = member["expirationTime"]
        if "view" in member:
            entry["view"] = member["view"]
        if "group_id" in member:
            entry["group_id"] = member["group_id"]
        if "domain" in member:
            entry["domain"] = member["domain"]
        normalized.append(entry)
    return normalized


async def fetch_current_user_email(http: httpx.AsyncClient) -> str | None:
    """Authenticated GitLab account email via ``GET /api/v4/user``, or ``None``."""
    payload = await _request_json_object(http, f"{API_BASE}/user")
    if payload is None:
        return None
    for key in ("email", "commit_email", "public_email"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


async def list_group_projects(http: httpx.AsyncClient, *, group_ref: str) -> list[dict[str, Any]]:
    """List non-archived projects (including subgroups) under ``group_ref``."""
    return await _paginate_list(
        http,
        f"{API_BASE}/groups/{_encode_ref(group_ref)}/projects",
        base_params={"include_subgroups": "true", "archived": "false"},
    )


async def get_project(
    http: httpx.AsyncClient,
    *,
    project_ref: str,
    allow_not_found: bool = False,
) -> dict[str, Any] | None:
    """Fetch one project's metadata, visibility, and feature access settings."""
    return await _request_json_object(
        http,
        f"{API_BASE}/projects/{_encode_ref(project_ref)}",
        allow_not_found=allow_not_found,
    )


async def list_project_members(
    http: httpx.AsyncClient, *, project_id: str | int
) -> list[dict[str, Any]]:
    """Fetch all direct and inherited group members of ``project_id``."""
    return await _paginate_list(
        http,
        f"{API_BASE}/projects/{_encode_ref(project_id)}/members/all",
    )


async def list_repository_tree(
    http: httpx.AsyncClient,
    *,
    project_id: str | int,
    ref: str | None = None,
) -> list[dict[str, Any]]:
    """Recursively list blobs/trees in the project repository (returns ``[]`` if empty/404)."""
    params: dict[str, str] = {"recursive": "true"}
    if ref:
        params["ref"] = ref
    return await _paginate_list(
        http,
        f"{API_BASE}/projects/{_encode_ref(project_id)}/repository/tree",
        base_params=params,
        allow_not_found=True,
    )


async def get_repository_file_raw(
    http: httpx.AsyncClient,
    *,
    project_id: str | int,
    file_path: str,
    ref: str,
    max_bytes: int,
) -> bytes | None:
    """Stream raw bytes of one repository file under ``max_bytes``; ``None`` if over cap/404."""
    return await _stream_capped(
        http,
        f"{API_BASE}/projects/{_encode_ref(project_id)}/repository/files/{_encode_ref(file_path)}/raw",
        params={"ref": ref},
        max_bytes=max_bytes,
        allow_not_found=True,
    )


async def list_repository_commits(
    http: httpx.AsyncClient,
    *,
    project_id: str | int,
    ref: str | None = None,
    since: str | None = None,
) -> list[dict[str, Any]]:
    """List repository commits since ``since`` (ISO-8601 UTC) on ``ref``."""
    params: dict[str, str] = {}
    if ref:
        params["ref_name"] = ref
    if since:
        params["since"] = since
    return await _paginate_list(
        http,
        f"{API_BASE}/projects/{_encode_ref(project_id)}/repository/commits",
        base_params=params,
        allow_not_found=True,
    )


async def list_project_issues(
    http: httpx.AsyncClient,
    *,
    project_id: str | int,
    updated_after: str | None = None,
) -> list[dict[str, Any]]:
    """List project issues, optionally filtered by ``updated_after``."""
    params: dict[str, str] = {
        "scope": "all",
        "order_by": "updated_at",
        "sort": "asc",
    }
    if updated_after:
        params["updated_after"] = updated_after
    return await _paginate_list(
        http,
        f"{API_BASE}/projects/{_encode_ref(project_id)}/issues",
        base_params=params,
    )


async def list_issue_notes(
    http: httpx.AsyncClient,
    *,
    project_id: str | int,
    issue_iid: int | str,
) -> list[dict[str, Any]]:
    """List discussion notes/comments on one project issue."""
    return await _paginate_list(
        http,
        f"{API_BASE}/projects/{_encode_ref(project_id)}/issues/{_encode_ref(issue_iid)}/notes",
        base_params={"sort": "asc"},
        allow_not_found=True,
    )


async def list_project_merge_requests(
    http: httpx.AsyncClient,
    *,
    project_id: str | int,
    updated_after: str | None = None,
) -> list[dict[str, Any]]:
    """List project merge requests, optionally filtered by ``updated_after``."""
    params: dict[str, str] = {
        "scope": "all",
        "order_by": "updated_at",
        "sort": "asc",
    }
    if updated_after:
        params["updated_after"] = updated_after
    return await _paginate_list(
        http,
        f"{API_BASE}/projects/{_encode_ref(project_id)}/merge_requests",
        base_params=params,
    )


async def list_merge_request_notes(
    http: httpx.AsyncClient,
    *,
    project_id: str | int,
    mr_iid: int | str,
) -> list[dict[str, Any]]:
    """List discussion notes/comments on one merge request."""
    return await _paginate_list(
        http,
        f"{API_BASE}/projects/{_encode_ref(project_id)}/merge_requests/{_encode_ref(mr_iid)}/notes",
        base_params={"sort": "asc"},
        allow_not_found=True,
    )


async def list_project_wikis(
    http: httpx.AsyncClient,
    *,
    project_id: str | int,
) -> list[dict[str, Any]]:
    """List project wiki pages with full content (returns ``[]`` if wiki 404s)."""
    return await _paginate_list(
        http,
        f"{API_BASE}/projects/{_encode_ref(project_id)}/wikis",
        base_params={"with_content": "1"},
        allow_not_found=True,
    )


__all__ = (
    "API_BASE",
    "GITLAB_HOST",
    "fetch_current_user_email",
    "get_project",
    "get_repository_file_raw",
    "list_group_projects",
    "list_issue_notes",
    "list_merge_request_notes",
    "list_project_issues",
    "list_project_members",
    "list_project_merge_requests",
    "list_project_wikis",
    "list_repository_commits",
    "list_repository_tree",
    "normalize_project_members",
)
