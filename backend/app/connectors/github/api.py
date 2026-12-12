"""Thin GitHub REST API helpers — plain httpx, no vendor SDK (ADR-0004/0019).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to the connector's fixed allowlist) and
returns plain dict/list/bytes projections of GitHub REST v3 responses; nothing
vendor-typed leaves this module's callers. Every request URL is constructed
from pinned ``api.github.com`` constants with URL-encoded path segments — no
user-supplied URLs or untrusted ``Link`` pagination targets are ever followed.

Fault posture:

* **429 / rate-limit 403 + Retry-After** — bounded backoff (never in the
  request path; connectors run inside the Celery sync task);
* **blob downloads are streamed under a hard byte cap** — oversized
  ``Content-Length`` is refused before reading and streamed chunks stop at
  ``cap + 1`` bytes, preventing unbounded worker memory/egress;
* **commit comparison 404/422** — base commit SHA is unreachable (force-push /
  history rewrite), raised as :class:`~app.connectors.base.CursorExpiredError`
  so the framework clears the cursor and falls back to a full resync;
* **all other faults** — typed, vendor-free
  :class:`~app.connectors.base.ConnectorError` (never raw vendor bodies).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
from datetime import datetime
from types import MappingProxyType
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

API_BASE = "https://api.github.com"
HTML_BASE = "https://github.com"

_API_HEADERS = MappingProxyType(
    {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
)
_RAW_BLOB_HEADERS = MappingProxyType(
    {
        "Accept": "application/vnd.github.raw+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
)

_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0
_PAGE_SIZE = 100
_MAX_PAGES = 50
_STREAM_CHUNK_BYTES = 64 * 1024


def _seg(value: str) -> str:
    """URL-encode a single path segment so slashes/queries can never escape."""
    return quote(value, safe="")


def _is_rate_limited(response: httpx.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code == 403:
        if response.headers.get("X-RateLimit-Remaining") == "0":
            return True
        if "Retry-After" in response.headers:
            return True
    return False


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
    headers: MappingProxyType[str, str] = _API_HEADERS,
    allow_not_found: bool = False,
) -> httpx.Response | None:
    """One guarded GET with bounded rate-limit backoff; typed errors only."""
    last_status = 0
    req_headers = dict(headers)
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, params=params, headers=req_headers)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"github api unreachable: {type(exc).__name__}",
                code="github_unreachable",
            ) from exc
        if _is_rate_limited(response):
            last_status = response.status_code
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if allow_not_found and response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise ConnectorError(
                f"github api returned {response.status_code}",
                code="github_api_error",
            )
        return response
    raise ConnectorError(
        f"github api rate limited ({last_status})",
        code="github_rate_limited",
    )


async def _request_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    allow_not_found: bool = False,
) -> Any:
    response = await _request(http, url, params=params, allow_not_found=allow_not_found)
    if response is None:
        return None
    try:
        return response.json()
    except ValueError as exc:
        raise ConnectorError(
            "github api returned a non-JSON body",
            code="github_api_error",
        ) from exc


async def _request_dict(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    allow_not_found: bool = False,
) -> dict[str, Any] | None:
    payload = await _request_json(http, url, params=params, allow_not_found=allow_not_found)
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise ConnectorError(
            "github api returned an unexpected shape",
            code="github_api_error",
        )
    return payload


async def _list_paginated(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    allow_not_found: bool = False,
) -> list[dict[str, Any]]:
    """Bounded page-number pagination (never follows arbitrary Link URLs)."""
    results: list[dict[str, Any]] = []
    base_params = dict(params) if params is not None else {}
    for page in range(1, _MAX_PAGES + 1):
        req_params = {
            **base_params,
            "per_page": str(_PAGE_SIZE),
            "page": str(page),
        }
        payload = await _request_json(http, url, params=req_params, allow_not_found=allow_not_found)
        if payload is None:
            return results
        if not isinstance(payload, list):
            raise ConnectorError(
                "github api returned an unexpected list shape",
                code="github_api_error",
            )
        batch = [item for item in payload if isinstance(item, dict)]
        results.extend(batch)
        if len(payload) < _PAGE_SIZE:
            return results
    return results


async def fetch_viewer_email(http: httpx.AsyncClient) -> str | None:
    """The authenticated user's verified email (``/user`` + ``/user/emails``)."""
    user = await _request_dict(http, f"{API_BASE}/user")
    if user is None:
        return None
    email = user.get("email")
    if isinstance(email, str) and email.strip():
        return email.strip()
    try:
        emails = await _request_json(http, f"{API_BASE}/user/emails", allow_not_found=True)
    except ConnectorError:
        return None
    if not isinstance(emails, list):
        return None
    fallback: str | None = None
    for entry in emails:
        if not isinstance(entry, dict):
            continue
        addr = entry.get("email")
        if not isinstance(addr, str) or not addr.strip():
            continue
        if entry.get("verified") is not True:
            continue
        if entry.get("primary") is True:
            return addr.strip()
        if fallback is None:
            fallback = addr.strip()
    return fallback


async def get_repo(http: httpx.AsyncClient, owner: str, repo: str) -> dict[str, Any] | None:
    """Repository metadata, or ``None`` if deleted / inaccessible (HTTP 404)."""
    return await _request_dict(
        http, f"{API_BASE}/repos/{_seg(owner)}/{_seg(repo)}", allow_not_found=True
    )


async def list_org_repos(http: httpx.AsyncClient, org: str) -> list[dict[str, Any]]:
    """All repositories visible to the authenticated user in ``org``."""
    return await _list_paginated(http, f"{API_BASE}/orgs/{_seg(org)}/repos", params={"type": "all"})


async def get_branch(http: httpx.AsyncClient, owner: str, repo: str, branch: str) -> dict[str, Any]:
    """Branch head metadata (carries ``commit.sha`` and ``commit.commit.tree.sha``)."""
    payload = await _request_dict(
        http, f"{API_BASE}/repos/{_seg(owner)}/{_seg(repo)}/branches/{_seg(branch)}"
    )
    if payload is None:
        raise ConnectorError("github branch response empty", code="github_api_error")
    return payload


async def get_git_tree(
    http: httpx.AsyncClient, owner: str, repo: str, tree_sha: str
) -> tuple[list[dict[str, Any]], bool]:
    """Recursive git tree entries + ``truncated`` flag for ``tree_sha``."""
    payload = await _request_dict(
        http,
        f"{API_BASE}/repos/{_seg(owner)}/{_seg(repo)}/git/trees/{_seg(tree_sha)}",
        params={"recursive": "1"},
    )
    if payload is None:
        raise ConnectorError("github git tree response empty", code="github_api_error")
    raw_tree = payload.get("tree")
    if not isinstance(raw_tree, list):
        raise ConnectorError("github git tree missing entries", code="github_api_error")
    entries = [entry for entry in raw_tree if isinstance(entry, dict)]
    truncated = payload.get("truncated") is True
    return entries, truncated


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


def _decode_json_blob(raw_body: bytes, max_bytes: int) -> bytes | None:
    """Decode a GitHub JSON base64 blob response under ``max_bytes``."""
    try:
        payload = json.loads(raw_body)
    except ValueError as exc:
        raise ConnectorError(
            "github blob returned malformed JSON", code="github_api_error"
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError("github blob returned unexpected JSON shape", code="github_api_error")
    declared_size = payload.get("size")
    if isinstance(declared_size, int) and declared_size > max_bytes:
        return None
    encoding = payload.get("encoding")
    content = payload.get("content")
    if encoding == "base64" and isinstance(content, str):
        try:
            decoded = base64.b64decode(content, validate=False)
        except (ValueError, binascii.Error) as exc:
            raise ConnectorError(
                "github blob contained invalid base64", code="github_api_error"
            ) from exc
        return None if len(decoded) > max_bytes else decoded
    if encoding == "utf-8" and isinstance(content, str):
        encoded = content.encode("utf-8")
        return None if len(encoded) > max_bytes else encoded
    return None


async def get_blob(
    http: httpx.AsyncClient,
    owner: str,
    repo: str,
    blob_sha: str,
    *,
    max_bytes: int,
) -> bytes | None:
    """Stream one immutable git blob under ``max_bytes``; ``None`` = over cap.

    Requests raw bytes via ``Accept: application/vnd.github.raw+json`` so
    symlinks are never dereferenced and memory is strictly bounded. Also
    accepts GitHub's JSON base64 blob representation under a bounded cap.
    """
    url = f"{API_BASE}/repos/{_seg(owner)}/{_seg(repo)}/git/blobs/{_seg(blob_sha)}"
    last_status = 0
    headers = dict(_RAW_BLOB_HEADERS)
    for attempt in range(_MAX_ATTEMPTS):
        try:
            async with http.stream("GET", url, headers=headers) as response:
                if _is_rate_limited(response):
                    last_status = response.status_code
                    if attempt < _MAX_ATTEMPTS - 1:
                        await asyncio.sleep(_retry_after_seconds(response))
                    continue
                if response.status_code == 404:
                    return None
                if response.status_code >= 400:
                    raise ConnectorError(
                        f"github api returned {response.status_code}",
                        code="github_api_error",
                    )
                content_type = (response.headers.get("Content-Type") or "").casefold()
                is_json = content_type.startswith("application/json")
                wire_cap = (max_bytes * 2 + 4096) if is_json else max_bytes
                if _declared_over_cap(response, wire_cap):
                    return None
                buffer = bytearray()
                step = min(_STREAM_CHUNK_BYTES, wire_cap + 1)
                async for chunk in response.aiter_bytes(chunk_size=step):
                    if _append_capped(buffer, chunk, wire_cap):
                        return None
                raw_bytes = bytes(buffer)
                if is_json:
                    return _decode_json_blob(raw_bytes, max_bytes)
                return raw_bytes
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"github api unreachable: {type(exc).__name__}",
                code="github_unreachable",
            ) from exc
    raise ConnectorError(
        f"github api rate limited ({last_status})",
        code="github_rate_limited",
    )


async def compare_commits(
    http: httpx.AsyncClient,
    owner: str,
    repo: str,
    base_sha: str,
    head_sha: str,
) -> dict[str, Any]:
    """Compare ``base_sha...head_sha``; raises :class:`CursorExpiredError` on 404/422."""
    url = (
        f"{API_BASE}/repos/{_seg(owner)}/{_seg(repo)}/compare/"
        f"{_seg(base_sha)}...{_seg(head_sha)}"
    )
    last_status = 0
    req_headers = dict(_API_HEADERS)
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, headers=req_headers)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"github api unreachable: {type(exc).__name__}",
                code="github_unreachable",
            ) from exc
        if _is_rate_limited(response):
            last_status = response.status_code
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code in {404, 422}:
            raise CursorExpiredError(
                f"github compare base commit unavailable (HTTP {response.status_code})"
            )
        if response.status_code >= 400:
            raise ConnectorError(
                f"github api returned {response.status_code}",
                code="github_api_error",
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise ConnectorError(
                "github api returned a non-JSON body", code="github_api_error"
            ) from exc
        if not isinstance(payload, dict):
            raise ConnectorError("github api returned an unexpected shape", code="github_api_error")
        return payload
    raise ConnectorError(
        f"github api rate limited ({last_status})",
        code="github_rate_limited",
    )


async def list_issues(
    http: httpx.AsyncClient,
    owner: str,
    repo: str,
    *,
    since: str | None = None,
) -> list[dict[str, Any]]:
    """Repository issues (excluding pull requests), optionally filtered by ``since``."""
    params: dict[str, str] = {
        "state": "all",
        "sort": "updated",
        "direction": "asc",
    }
    if since is not None:
        params["since"] = since
    items = await _list_paginated(
        http, f"{API_BASE}/repos/{_seg(owner)}/{_seg(repo)}/issues", params=params
    )
    return [item for item in items if "pull_request" not in item]


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


async def list_pulls(
    http: httpx.AsyncClient,
    owner: str,
    repo: str,
    *,
    since: str | None = None,
) -> list[dict[str, Any]]:
    """Repository pull requests, stopping early when ``updated_at < since``."""
    cutoff = _parse_iso(since) if since is not None else None
    results: list[dict[str, Any]] = []
    url = f"{API_BASE}/repos/{_seg(owner)}/{_seg(repo)}/pulls"
    for page in range(1, _MAX_PAGES + 1):
        payload = await _request_json(
            http,
            url,
            params={
                "state": "all",
                "sort": "updated",
                "direction": "desc",
                "per_page": str(_PAGE_SIZE),
                "page": str(page),
            },
        )
        if not isinstance(payload, list):
            raise ConnectorError(
                "github api returned an unexpected list shape",
                code="github_api_error",
            )
        stop = False
        for item in payload:
            if not isinstance(item, dict):
                continue
            if cutoff is not None:
                updated = _parse_iso(item.get("updated_at"))
                if updated is not None and updated < cutoff:
                    stop = True
                    break
            results.append(item)
        if stop or len(payload) < _PAGE_SIZE:
            break
    return results


async def list_issue_comments(
    http: httpx.AsyncClient, owner: str, repo: str, number: int
) -> list[dict[str, Any]]:
    """Issue/PR conversation comments for ``number``."""
    return await _list_paginated(
        http,
        f"{API_BASE}/repos/{_seg(owner)}/{_seg(repo)}/issues/{number}/comments",
    )


async def list_pr_review_comments(
    http: httpx.AsyncClient, owner: str, repo: str, number: int
) -> list[dict[str, Any]]:
    """Inline PR review comments for ``number``."""
    return await _list_paginated(
        http,
        f"{API_BASE}/repos/{_seg(owner)}/{_seg(repo)}/pulls/{number}/comments",
        allow_not_found=True,
    )


async def list_collaborators(
    http: httpx.AsyncClient, owner: str, repo: str
) -> list[dict[str, Any]]:
    """Repository collaborators with their effective role/permissions."""
    return await _list_paginated(
        http,
        f"{API_BASE}/repos/{_seg(owner)}/{_seg(repo)}/collaborators",
        params={"affiliation": "all"},
    )


async def list_repo_teams(http: httpx.AsyncClient, owner: str, repo: str) -> list[dict[str, Any]]:
    """Org teams granted access to ``owner/repo`` (empty list for personal repos)."""
    return await _list_paginated(
        http,
        f"{API_BASE}/repos/{_seg(owner)}/{_seg(repo)}/teams",
        allow_not_found=True,
    )


async def list_team_members(
    http: httpx.AsyncClient, org: str, team_slug: str
) -> list[dict[str, Any]]:
    """Active members of org team ``team_slug``."""
    return await _list_paginated(
        http,
        f"{API_BASE}/orgs/{_seg(org)}/teams/{_seg(team_slug)}/members",
    )


async def get_user(http: httpx.AsyncClient, login: str) -> dict[str, Any] | None:
    """User profile lookup by GitHub login, or ``None`` on 404."""
    return await _request_dict(http, f"{API_BASE}/users/{_seg(login)}", allow_not_found=True)


__all__ = (
    "API_BASE",
    "HTML_BASE",
    "compare_commits",
    "fetch_viewer_email",
    "get_blob",
    "get_branch",
    "get_git_tree",
    "get_repo",
    "get_user",
    "list_collaborators",
    "list_issue_comments",
    "list_issues",
    "list_org_repos",
    "list_pr_review_comments",
    "list_pulls",
    "list_repo_teams",
    "list_team_members",
)
