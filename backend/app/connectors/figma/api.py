"""Thin Figma REST v1 HTTP helpers — plain httpx, no vendor SDK (ADR-0019 §4/§5).

Every function accepts the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to ``("www.figma.com", "api.figma.com")``)
and returns plain Python dicts/lists; nothing vendor-typed escapes (ADR-0004).

All requests target ``https://api.figma.com/v1``:

* ``GET /v1/me`` — post-exchange identity & health probe;
* ``GET /v1/teams/{team_id}/projects`` — projects in the configured Figma team;
* ``GET /v1/teams/{team_id}/permissions`` — team-level member/access metadata;
* ``GET /v1/projects/{project_id}/permissions`` — project-level access metadata;
* ``GET /v1/projects/{project_id}/files`` — files (and optional branches) in a
  project with ``last_modified`` timestamps;
* ``GET /v1/files/{file_key}`` — full file document tree, version, components,
  and component sets;
* ``GET /v1/files/{file_key}/comments`` — design comments on a file.

No user-supplied URL is ever dialled: every request target is built here from
validated identifiers, so leaving the pinned host set is impossible by
construction.
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Pinned Figma REST v1 API base URL.
API_BASE = "https://api.figma.com/v1"

# Bounded 429 retry handling.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0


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
    headers: dict[str, str] | None = None,
    allow_not_found: bool = False,
    allow_not_modified: bool = False,
) -> httpx.Response | None:
    """One guarded GET with bounded 429 backoff; typed errors, never vendor ones."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"figma api unreachable: {type(exc).__name__}",
                code="figma_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("figma sync cursor expired (HTTP 410)")
        if allow_not_modified and response.status_code == 304:
            return None
        if allow_not_found and response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise ConnectorError(
                f"figma api returned {response.status_code}",
                code="figma_api_error",
            )
        return response
    raise ConnectorError(
        f"figma api returned {last_status}",
        code="figma_rate_limited",
    )


async def _request_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    allow_not_found: bool = False,
    allow_not_modified: bool = False,
) -> dict[str, Any] | None:
    response = await _request(
        http,
        url,
        params=params,
        headers=headers,
        allow_not_found=allow_not_found,
        allow_not_modified=allow_not_modified,
    )
    if response is None:
        return None
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "figma api returned a non-JSON body",
            code="figma_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "figma api returned an unexpected shape",
            code="figma_api_error",
        )
    return payload


async def fetch_me_email(http: httpx.AsyncClient) -> str | None:
    """Authenticated Figma account email via ``GET /v1/me``, or ``None``."""
    payload = await _request_json(http, f"{API_BASE}/me")
    if payload is None:
        return None
    email = payload.get("email")
    return email if isinstance(email, str) and email else None


async def list_team_projects(
    http: httpx.AsyncClient,
    *,
    team_id: str,
) -> dict[str, Any]:
    """Fetch ``GET /v1/teams/{team_id}/projects``."""
    safe_team = quote(team_id, safe="")
    payload = await _request_json(http, f"{API_BASE}/teams/{safe_team}/projects")
    if payload is None:
        raise ConnectorError("figma team projects response empty", code="figma_api_error")
    return payload


async def get_team_permissions(
    http: httpx.AsyncClient,
    *,
    team_id: str,
) -> dict[str, Any]:
    """Fetch team-level membership / permission metadata."""
    safe_team = quote(team_id, safe="")
    payload = await _request_json(http, f"{API_BASE}/teams/{safe_team}/permissions")
    if payload is None:
        raise ConnectorError("figma team permissions response empty", code="figma_api_error")
    return payload


async def get_project_permissions(
    http: httpx.AsyncClient,
    *,
    project_id: str,
) -> dict[str, Any]:
    """Fetch project-level membership / permission metadata."""
    safe_project = quote(project_id, safe="")
    payload = await _request_json(http, f"{API_BASE}/projects/{safe_project}/permissions")
    if payload is None:
        raise ConnectorError("figma project permissions response empty", code="figma_api_error")
    return payload


async def list_project_files(
    http: httpx.AsyncClient,
    *,
    project_id: str,
    branch_data: bool = False,
    modified_since: str | None = None,
) -> dict[str, Any] | None:
    """Fetch ``GET /v1/projects/{project_id}/files``; ``None`` on HTTP 304."""
    safe_project = quote(project_id, safe="")
    params: dict[str, str] | None = {"branch_data": "true"} if branch_data else None
    headers: dict[str, str] | None = (
        {"If-Modified-Since": modified_since} if modified_since else None
    )
    return await _request_json(
        http,
        f"{API_BASE}/projects/{safe_project}/files",
        params=params,
        headers=headers,
        allow_not_modified=bool(modified_since),
    )


async def get_file(
    http: httpx.AsyncClient,
    *,
    file_key: str,
    branch_data: bool = False,
    allow_not_found: bool = False,
) -> dict[str, Any] | None:
    """Fetch ``GET /v1/files/{file_key}``; ``None`` if 404 and ``allow_not_found``."""
    safe_key = quote(file_key, safe="")
    params: dict[str, str] | None = {"branch_data": "true"} if branch_data else None
    return await _request_json(
        http,
        f"{API_BASE}/files/{safe_key}",
        params=params,
        allow_not_found=allow_not_found,
    )


async def list_file_comments(
    http: httpx.AsyncClient,
    *,
    file_key: str,
) -> list[dict[str, Any]]:
    """Fetch ``GET /v1/files/{file_key}/comments``."""
    safe_key = quote(file_key, safe="")
    payload = await _request_json(http, f"{API_BASE}/files/{safe_key}/comments")
    if payload is None:
        return []
    raw_comments = payload.get("comments")
    if not isinstance(raw_comments, list):
        return []
    return [c for c in raw_comments if isinstance(c, dict)]


__all__ = (
    "API_BASE",
    "fetch_me_email",
    "get_file",
    "get_project_permissions",
    "get_team_permissions",
    "list_file_comments",
    "list_project_files",
    "list_team_projects",
)
