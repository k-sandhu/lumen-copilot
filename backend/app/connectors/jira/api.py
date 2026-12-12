"""Thin Jira Cloud REST API v3 helpers — plain httpx, no vendor SDK (ADR-0019 §4/§5).

Every helper operates on the framework-supplied authenticated, host-pinned
``httpx.AsyncClient`` (``run.http``) and returns plain dict/list projections of
Jira Cloud REST responses; nothing vendor-typed crosses the connector boundary
(ADR-0004). Every request URL is constructed from the fixed pinned host
``api.atlassian.com``.
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Fixed pinned Atlassian API host (ADR-0009 §3 / ADR-0019 §5).
ATLASSIAN_API_BASE = "https://api.atlassian.com"

# Bounded 429 retry policy (never in the request path; Celery sync workers only).
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0
_PAGE_SIZE = 50
_MAX_PAGES = 500


def _jira_base(cloud_id: str) -> str:
    safe_cloud = quote(cloud_id, safe="")
    return f"{ATLASSIAN_API_BASE}/ex/jira/{safe_cloud}/rest/api/3"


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
    allow_404: bool = False,
) -> httpx.Response | None:
    """One guarded GET with bounded 429 backoff; raises typed ConnectorError only."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, params=params)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"jira api unreachable: {type(exc).__name__}", code="jira_unreachable"
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("jira api rejected sync cursor (HTTP 410)")
        if allow_404 and response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise ConnectorError(f"jira api returned {response.status_code}", code="jira_api_error")
        return response
    raise ConnectorError(f"jira api returned {last_status}", code="jira_rate_limited")


async def _request_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    allow_404: bool = False,
) -> dict[str, Any] | None:
    response = await _request(http, url, params=params, allow_404=allow_404)
    if response is None:
        return None
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError("jira api returned a non-JSON body", code="jira_api_error") from exc
    if not isinstance(payload, dict):
        raise ConnectorError("jira api returned an unexpected shape", code="jira_api_error")
    return payload


async def fetch_account_email(http: httpx.AsyncClient) -> str | None:
    """Fetch the authenticated Atlassian account's email via ``/me``."""
    payload = await _request_json(http, f"{ATLASSIAN_API_BASE}/me")
    if payload is None:
        return None
    email = payload.get("email")
    return email if isinstance(email, str) and email else None


async def fetch_myself(http: httpx.AsyncClient, cloud_id: str) -> dict[str, Any]:
    """Verify site reachability and token validity via Jira's ``/myself``."""
    payload = await _request_json(http, f"{_jira_base(cloud_id)}/myself")
    assert payload is not None  # allow_404=False  # noqa: S101
    return payload


async def list_projects(http: httpx.AsyncClient, cloud_id: str) -> list[dict[str, Any]]:
    """List all Jira Cloud projects visible to the connected account."""
    projects: list[dict[str, Any]] = []
    start_at = 0
    for _ in range(_MAX_PAGES):
        payload = await _request_json(
            http,
            f"{_jira_base(cloud_id)}/project/search",
            params={
                "startAt": str(start_at),
                "maxResults": str(_PAGE_SIZE),
                "expand": "lead",
            },
        )
        assert payload is not None  # noqa: S101
        values = payload.get("values")
        batch = (
            [entry for entry in values if isinstance(entry, dict)]
            if isinstance(values, list)
            else []
        )
        projects.extend(batch)
        is_last = payload.get("isLast")
        total = payload.get("total")
        if is_last is True or not batch:
            return projects
        start_at += len(batch)
        if isinstance(total, int) and start_at >= total:
            return projects
    return projects


async def get_project_permission_scheme(
    http: httpx.AsyncClient, cloud_id: str, project_key: str
) -> dict[str, Any]:
    """Fetch a project's expanded permission scheme."""
    safe_key = quote(project_key, safe="")
    payload = await _request_json(
        http,
        f"{_jira_base(cloud_id)}/project/{safe_key}/permissionscheme",
        params={"expand": "permissions,user,projectRole,group"},
    )
    assert payload is not None  # noqa: S101
    return payload


async def get_project_role(
    http: httpx.AsyncClient, cloud_id: str, project_key: str, role_id: str
) -> dict[str, Any]:
    """Fetch actors for one role within a project."""
    safe_key = quote(project_key, safe="")
    safe_role = quote(role_id, safe="")
    payload = await _request_json(
        http, f"{_jira_base(cloud_id)}/project/{safe_key}/role/{safe_role}"
    )
    assert payload is not None  # noqa: S101
    return payload


async def get_project_issue_security_scheme(
    http: httpx.AsyncClient, cloud_id: str, project_key: str
) -> dict[str, Any] | None:
    """Fetch a project's issue-level security scheme, or ``None`` if unassigned (404)."""
    safe_key = quote(project_key, safe="")
    return await _request_json(
        http,
        f"{_jira_base(cloud_id)}/project/{safe_key}/issuesecuritylevelscheme",
        allow_404=True,
    )


async def list_issue_security_scheme_members(
    http: httpx.AsyncClient, cloud_id: str, scheme_id: str
) -> list[dict[str, Any]]:
    """Fetch all security level members for an issue security scheme."""
    safe_scheme = quote(scheme_id, safe="")
    members: list[dict[str, Any]] = []
    start_at = 0
    for _ in range(_MAX_PAGES):
        payload = await _request_json(
            http,
            f"{_jira_base(cloud_id)}/issuesecurityschemes/{safe_scheme}/members",
            params={"startAt": str(start_at), "maxResults": str(_PAGE_SIZE)},
        )
        assert payload is not None  # noqa: S101
        values = payload.get("values")
        batch = (
            [entry for entry in values if isinstance(entry, dict)]
            if isinstance(values, list)
            else []
        )
        members.extend(batch)
        is_last = payload.get("isLast")
        total = payload.get("total")
        if is_last is True or not batch:
            return members
        start_at += len(batch)
        if isinstance(total, int) and start_at >= total:
            return members
    return members


async def get_user(http: httpx.AsyncClient, cloud_id: str, account_id: str) -> dict[str, Any]:
    """Fetch one Jira Cloud user profile by ``accountId``."""
    payload = await _request_json(
        http,
        f"{_jira_base(cloud_id)}/user",
        params={"accountId": account_id},
    )
    assert payload is not None  # noqa: S101
    return payload


async def search_issues(
    http: httpx.AsyncClient,
    cloud_id: str,
    *,
    jql: str,
    fields: str,
    max_items: int | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Search Jira issues via ``/search/jql`` (supports ``nextPageToken`` and ``startAt``).

    Returns ``(issues, truncated)``. When ``max_items`` is supplied and more
    issues exist than ``max_items``, pagination stops early and returns
    ``truncated=True`` so cascade budget checks can fail closed immediately.
    """
    issues: list[dict[str, Any]] = []
    next_page_token: str | None = None
    start_at = 0
    for _ in range(_MAX_PAGES):
        params: dict[str, str] = {
            "jql": jql,
            "fields": fields,
            "maxResults": str(_PAGE_SIZE),
        }
        if next_page_token is not None:
            params["nextPageToken"] = next_page_token
        elif start_at > 0:
            params["startAt"] = str(start_at)
        payload = await _request_json(
            http,
            f"{_jira_base(cloud_id)}/search/jql",
            params=params,
        )
        assert payload is not None  # noqa: S101
        raw_issues = payload.get("issues")
        batch = (
            [entry for entry in raw_issues if isinstance(entry, dict)]
            if isinstance(raw_issues, list)
            else []
        )
        for entry in batch:
            if max_items is not None and len(issues) >= max_items:
                return issues, True
            issues.append(entry)

        token = payload.get("nextPageToken")
        is_last = payload.get("isLast")
        if isinstance(token, str) and token:
            next_page_token = token
            continue
        if is_last is True:
            return issues, False
        total = payload.get("total")
        if isinstance(total, int) and batch:
            start_at += len(batch)
            if start_at < total:
                continue
        return issues, False
    return issues, True


async def list_issue_comments(
    http: httpx.AsyncClient, cloud_id: str, issue_key: str
) -> list[dict[str, Any]]:
    """Fetch all comments for a single Jira issue (paginated)."""
    safe_key = quote(issue_key, safe="")
    comments: list[dict[str, Any]] = []
    start_at = 0
    for _ in range(_MAX_PAGES):
        payload = await _request_json(
            http,
            f"{_jira_base(cloud_id)}/issue/{safe_key}/comment",
            params={"startAt": str(start_at), "maxResults": str(_PAGE_SIZE)},
        )
        assert payload is not None  # noqa: S101
        raw_comments = payload.get("comments")
        batch = (
            [entry for entry in raw_comments if isinstance(entry, dict)]
            if isinstance(raw_comments, list)
            else []
        )
        comments.extend(batch)
        total = payload.get("total")
        if not batch or not isinstance(total, int):
            return comments
        start_at += len(batch)
        if start_at >= total:
            return comments
    return comments


__all__ = (
    "ATLASSIAN_API_BASE",
    "fetch_account_email",
    "fetch_myself",
    "get_project_issue_security_scheme",
    "get_project_permission_scheme",
    "get_project_role",
    "get_user",
    "list_issue_comments",
    "list_issue_security_scheme_members",
    "list_projects",
    "search_issues",
)
