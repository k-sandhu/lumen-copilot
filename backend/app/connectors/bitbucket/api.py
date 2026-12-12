"""Thin Bitbucket Cloud REST v2.0 helpers — plain httpx, no vendor SDK (ADR-0004/0019).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to the connector's fixed allowlist) and
returns plain dict/list/bytes projections of Bitbucket Cloud REST v2.0
responses; nothing vendor-typed leaves this module's callers. Every request URL
is constructed from pinned ``api.bitbucket.org/2.0`` constants with URL-encoded
path segments, and any paginated ``next`` link is verified to stay strictly
within ``https://api.bitbucket.org/2.0/`` before following.

Fault posture:

* **429 + Retry-After** — bounded backoff (never in the request path;
  connectors run inside the Celery sync task);
* **source file downloads are streamed under a hard byte cap** — oversized
  ``Content-Length`` is refused before reading and streamed chunks stop at
  ``cap + 1`` bytes, preventing unbounded worker memory/egress;
* **commit diffstat 404/422** — base commit hash is unreachable (force-push /
  history rewrite), raised as :class:`~app.connectors.base.CursorExpiredError`
  so the framework clears the cursor and falls back to a full resync;
* **all other faults** — typed, vendor-free
  :class:`~app.connectors.base.ConnectorError` (never raw vendor bodies).
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import MappingProxyType
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

API_BASE = "https://api.bitbucket.org/2.0"
HTML_BASE = "https://bitbucket.org"

_API_HEADERS = MappingProxyType({"Accept": "application/json"})

_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0
_PAGE_SIZE = 100
_MAX_PAGES = 50
_STREAM_CHUNK_BYTES = 64 * 1024


def _seg(value: str) -> str:
    """URL-encode a single path segment so slashes/queries can never escape."""
    return quote(value, safe="")


def _encode_repo_path(path: str) -> str:
    """URL-encode each segment of a validated repo-relative POSIX path."""
    return "/".join(_seg(part) for part in path.split("/"))


def _validate_next_url(next_url: object) -> str | None:
    """Verify a Bitbucket pagination ``next`` URL stays on pinned API_BASE."""
    if next_url is None or next_url == "":
        return None
    if not isinstance(next_url, str):
        raise ConnectorError(
            "bitbucket api returned a malformed pagination link",
            code="bitbucket_api_error",
        )
    parts = urlsplit(next_url)
    if (
        parts.scheme.lower() != "https"
        or (parts.hostname or "").casefold() != "api.bitbucket.org"
        or parts.port is not None
        or not parts.path.startswith("/2.0/")
    ):
        raise ConnectorError(
            "bitbucket api returned an off-origin pagination link",
            code="bitbucket_api_error",
        )
    return next_url


def _is_rate_limited(response: httpx.Response) -> bool:
    return response.status_code == 429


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
    params: dict[str, str] | tuple[tuple[str, str], ...] | None = None,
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
                f"bitbucket api unreachable: {type(exc).__name__}",
                code="bitbucket_unreachable",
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
                f"bitbucket api returned {response.status_code}",
                code="bitbucket_api_error",
            )
        return response
    raise ConnectorError(
        f"bitbucket api rate limited ({last_status})",
        code="bitbucket_rate_limited",
    )


async def _request_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | tuple[tuple[str, str], ...] | None = None,
    allow_not_found: bool = False,
) -> Any:
    response = await _request(http, url, params=params, allow_not_found=allow_not_found)
    if response is None:
        return None
    try:
        return response.json()
    except ValueError as exc:
        raise ConnectorError(
            "bitbucket api returned a non-JSON body",
            code="bitbucket_api_error",
        ) from exc


async def _request_dict(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | tuple[tuple[str, str], ...] | None = None,
    allow_not_found: bool = False,
) -> dict[str, Any] | None:
    payload = await _request_json(http, url, params=params, allow_not_found=allow_not_found)
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise ConnectorError(
            "bitbucket api returned an unexpected shape",
            code="bitbucket_api_error",
        )
    return payload


async def _list_paginated(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | tuple[tuple[str, str], ...] | None = None,
    allow_not_found: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Bounded Bitbucket ``{values, next}`` pagination; returns ``(items, truncated)``."""
    results: list[dict[str, Any]] = []
    next_url: str | None = url
    first_params: list[tuple[str, str]] = []
    if isinstance(params, dict):
        first_params = list(params.items())
    elif isinstance(params, tuple):
        first_params = list(params)
    if not any(k == "pagelen" for k, _ in first_params):
        first_params.append(("pagelen", str(_PAGE_SIZE)))
    first_query = tuple(first_params)

    for page_index in range(_MAX_PAGES):
        req_params: tuple[tuple[str, str], ...] | None = first_query if page_index == 0 else None
        assert next_url is not None
        payload = await _request_dict(
            http,
            next_url,
            params=req_params,
            allow_not_found=allow_not_found,
        )
        if payload is None:
            return results, False
        raw_values = payload.get("values")
        if not isinstance(raw_values, list):
            raise ConnectorError(
                "bitbucket api returned an unexpected list shape",
                code="bitbucket_api_error",
            )
        results.extend(item for item in raw_values if isinstance(item, dict))
        validated_next = _validate_next_url(payload.get("next"))
        if validated_next is None:
            return results, False
        next_url = validated_next
    return results, True


async def fetch_viewer_email(http: httpx.AsyncClient) -> str | None:
    """The authenticated user's confirmed email (``/user`` + ``/user/emails``)."""
    user = await _request_dict(http, f"{API_BASE}/user")
    if user is None:
        return None
    email = user.get("email")
    if isinstance(email, str) and email.strip():
        return email.strip()
    try:
        emails_payload = await _request_dict(http, f"{API_BASE}/user/emails", allow_not_found=True)
    except ConnectorError:
        return None
    if emails_payload is None:
        return None
    values = emails_payload.get("values")
    if not isinstance(values, list):
        return None
    fallback: str | None = None
    for entry in values:
        if not isinstance(entry, dict):
            continue
        addr = entry.get("email")
        if not isinstance(addr, str) or not addr.strip():
            continue
        if entry.get("is_confirmed") is not True:
            continue
        if entry.get("is_primary") is True:
            return addr.strip()
        if fallback is None:
            fallback = addr.strip()
    return fallback


async def get_repo(
    http: httpx.AsyncClient, workspace: str, repo_slug: str
) -> dict[str, Any] | None:
    """Repository metadata, or ``None`` if deleted / inaccessible (HTTP 404)."""
    return await _request_dict(
        http,
        f"{API_BASE}/repositories/{_seg(workspace)}/{_seg(repo_slug)}",
        allow_not_found=True,
    )


async def list_workspace_repos(http: httpx.AsyncClient, workspace: str) -> list[dict[str, Any]]:
    """All repositories visible to the authenticated user in ``workspace``."""
    items, _ = await _list_paginated(http, f"{API_BASE}/repositories/{_seg(workspace)}")
    return items


async def get_branch(
    http: httpx.AsyncClient, workspace: str, repo_slug: str, branch: str
) -> dict[str, Any]:
    """Branch head metadata (carries ``target.hash`` and ``target.date``)."""
    payload = await _request_dict(
        http,
        f"{API_BASE}/repositories/{_seg(workspace)}/{_seg(repo_slug)}/refs/branches/{_seg(branch)}",
    )
    if payload is None:
        raise ConnectorError("bitbucket branch response empty", code="bitbucket_api_error")
    return payload


async def list_repo_tree(
    http: httpx.AsyncClient,
    workspace: str,
    repo_slug: str,
    commit_hash: str,
    *,
    max_depth: int = 10,
) -> tuple[list[dict[str, Any]], bool]:
    """Recursive source tree entries + ``truncated`` flag at ``commit_hash``."""
    return await _list_paginated(
        http,
        f"{API_BASE}/repositories/{_seg(workspace)}/{_seg(repo_slug)}/src/{_seg(commit_hash)}/",
        params={"max_depth": str(max_depth)},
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


async def get_file_content(
    http: httpx.AsyncClient,
    workspace: str,
    repo_slug: str,
    commit_hash: str,
    path: str,
    *,
    max_bytes: int,
) -> bytes | None:
    """Stream one repository file under ``max_bytes``; ``None`` = over cap or 404."""
    url = (
        f"{API_BASE}/repositories/{_seg(workspace)}/{_seg(repo_slug)}"
        f"/src/{_seg(commit_hash)}/{_encode_repo_path(path)}"
    )
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            async with http.stream("GET", url) as response:
                if _is_rate_limited(response):
                    last_status = response.status_code
                    if attempt < _MAX_ATTEMPTS - 1:
                        await asyncio.sleep(_retry_after_seconds(response))
                    continue
                if response.status_code == 404:
                    return None
                if response.status_code >= 400:
                    raise ConnectorError(
                        f"bitbucket api returned {response.status_code}",
                        code="bitbucket_api_error",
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
                f"bitbucket api unreachable: {type(exc).__name__}",
                code="bitbucket_unreachable",
            ) from exc
    raise ConnectorError(
        f"bitbucket api rate limited ({last_status})",
        code="bitbucket_rate_limited",
    )


async def diffstat_commits(
    http: httpx.AsyncClient,
    workspace: str,
    repo_slug: str,
    base_hash: str,
    head_hash: str,
) -> tuple[list[dict[str, Any]] | None, bool]:
    """Diffstat between ``base_hash`` and ``head_hash``.

    Raises :class:`CursorExpiredError` on HTTP 404/422. Returns
    ``(entries, truncated)``; ``entries=None`` signals a malformed
    response payload (caller marks the page ``INCOMPLETE``).
    """
    url = (
        f"{API_BASE}/repositories/{_seg(workspace)}/{_seg(repo_slug)}"
        f"/diffstat/{_seg(base_hash)}..{_seg(head_hash)}"
    )
    results: list[dict[str, Any]] = []
    next_url: str | None = url
    first_params: dict[str, str] = {"pagelen": str(_PAGE_SIZE)}

    for page_index in range(_MAX_PAGES):
        last_status = 0
        req_params = first_params if page_index == 0 else None
        assert next_url is not None
        response: httpx.Response | None = None
        for attempt in range(_MAX_ATTEMPTS):
            try:
                response = await http.get(next_url, params=req_params, headers=dict(_API_HEADERS))
            except httpx.HTTPError as exc:
                raise ConnectorError(
                    f"bitbucket api unreachable: {type(exc).__name__}",
                    code="bitbucket_unreachable",
                ) from exc
            if _is_rate_limited(response):
                last_status = response.status_code
                if attempt < _MAX_ATTEMPTS - 1:
                    await asyncio.sleep(_retry_after_seconds(response))
                continue
            if response.status_code in {404, 422}:
                raise CursorExpiredError(
                    f"bitbucket diffstat base commit unavailable (HTTP {response.status_code})"
                )
            if response.status_code >= 400:
                raise ConnectorError(
                    f"bitbucket api returned {response.status_code}",
                    code="bitbucket_api_error",
                )
            break
        else:
            raise ConnectorError(
                f"bitbucket api rate limited ({last_status})",
                code="bitbucket_rate_limited",
            )
        assert response is not None
        try:
            payload = response.json()
        except ValueError as exc:
            raise ConnectorError(
                "bitbucket api returned a non-JSON body",
                code="bitbucket_api_error",
            ) from exc
        if not isinstance(payload, dict):
            return None, True
        raw_values = payload.get("values")
        if not isinstance(raw_values, list):
            return None, True
        results.extend(item for item in raw_values if isinstance(item, dict))
        validated_next = _validate_next_url(payload.get("next"))
        if validated_next is None:
            return results, False
        next_url = validated_next
    return results, True


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


async def list_pull_requests(
    http: httpx.AsyncClient,
    workspace: str,
    repo_slug: str,
    *,
    since: str | None = None,
) -> list[dict[str, Any]]:
    """Repository pull requests across all states, stopping early when ``updated_on < since``."""
    cutoff = _parse_iso(since) if since is not None else None
    url = f"{API_BASE}/repositories/{_seg(workspace)}/{_seg(repo_slug)}/pullrequests"
    params: list[tuple[str, str]] = [
        ("state", "OPEN"),
        ("state", "MERGED"),
        ("state", "DECLINED"),
        ("state", "SUPERSEDED"),
        ("sort", "-updated_on"),
        ("pagelen", str(_PAGE_SIZE)),
    ]
    if since is not None:
        params.append(("q", f"updated_on >= {since}"))
    first_query = tuple(params)

    results: list[dict[str, Any]] = []
    next_url: str | None = url
    for page_index in range(_MAX_PAGES):
        assert next_url is not None
        payload = await _request_dict(
            http,
            next_url,
            params=first_query if page_index == 0 else None,
        )
        if payload is None:
            break
        raw_values = payload.get("values")
        if not isinstance(raw_values, list):
            raise ConnectorError(
                "bitbucket api returned an unexpected list shape",
                code="bitbucket_api_error",
            )
        stop = False
        for item in raw_values:
            if not isinstance(item, dict):
                continue
            if cutoff is not None:
                updated = _parse_iso(item.get("updated_on"))
                if updated is not None and updated < cutoff:
                    stop = True
                    break
            results.append(item)
        if stop:
            break
        next_url = _validate_next_url(payload.get("next"))
        if next_url is None:
            break
    return results


async def list_pr_comments(
    http: httpx.AsyncClient, workspace: str, repo_slug: str, pr_id: int
) -> list[dict[str, Any]]:
    """General and inline comments for pull request ``pr_id``."""
    items, _ = await _list_paginated(
        http,
        f"{API_BASE}/repositories/{_seg(workspace)}/{_seg(repo_slug)}/pullrequests/{pr_id}/comments",
        allow_not_found=True,
    )
    return items


async def list_issues(
    http: httpx.AsyncClient,
    workspace: str,
    repo_slug: str,
    *,
    since: str | None = None,
) -> list[dict[str, Any]]:
    """Repository issues (empty list on 404 when issue tracker is disabled)."""
    cutoff = _parse_iso(since) if since is not None else None
    url = f"{API_BASE}/repositories/{_seg(workspace)}/{_seg(repo_slug)}/issues"
    params: list[tuple[str, str]] = [
        ("sort", "-updated_on"),
        ("pagelen", str(_PAGE_SIZE)),
    ]
    if since is not None:
        params.append(("q", f"updated_on >= {since}"))
    first_query = tuple(params)

    results: list[dict[str, Any]] = []
    next_url: str | None = url
    for page_index in range(_MAX_PAGES):
        assert next_url is not None
        payload = await _request_dict(
            http,
            next_url,
            params=first_query if page_index == 0 else None,
            allow_not_found=True,
        )
        if payload is None:
            break
        raw_values = payload.get("values")
        if not isinstance(raw_values, list):
            raise ConnectorError(
                "bitbucket api returned an unexpected list shape",
                code="bitbucket_api_error",
            )
        stop = False
        for item in raw_values:
            if not isinstance(item, dict):
                continue
            if cutoff is not None:
                updated = _parse_iso(item.get("updated_on"))
                if updated is not None and updated < cutoff:
                    stop = True
                    break
            results.append(item)
        if stop:
            break
        next_url = _validate_next_url(payload.get("next"))
        if next_url is None:
            break
    return results


async def list_issue_comments(
    http: httpx.AsyncClient, workspace: str, repo_slug: str, issue_id: int
) -> list[dict[str, Any]]:
    """Conversation comments for issue ``issue_id``."""
    items, _ = await _list_paginated(
        http,
        f"{API_BASE}/repositories/{_seg(workspace)}/{_seg(repo_slug)}/issues/{issue_id}/comments",
        allow_not_found=True,
    )
    return items


async def list_repo_user_permissions(
    http: httpx.AsyncClient, workspace: str, repo_slug: str
) -> list[dict[str, Any]]:
    """Explicit repository user permissions (``permissions-config/users``)."""
    items, _ = await _list_paginated(
        http,
        f"{API_BASE}/repositories/{_seg(workspace)}/{_seg(repo_slug)}/permissions-config/users",
    )
    return items


async def list_repo_group_permissions(
    http: httpx.AsyncClient, workspace: str, repo_slug: str
) -> list[dict[str, Any]]:
    """Repository group permissions (``permissions-config/groups``; empty on 404)."""
    items, _ = await _list_paginated(
        http,
        f"{API_BASE}/repositories/{_seg(workspace)}/{_seg(repo_slug)}/permissions-config/groups",
        allow_not_found=True,
    )
    return items


async def list_group_members(
    http: httpx.AsyncClient, workspace: str, group_slug: str
) -> list[dict[str, Any]]:
    """Members of a workspace group (empty on 404)."""
    items, _ = await _list_paginated(
        http,
        f"{API_BASE}/workspaces/{_seg(workspace)}/groups/{_seg(group_slug)}/members",
        allow_not_found=True,
    )
    return items


async def get_user(http: httpx.AsyncClient, account_id: str) -> dict[str, Any] | None:
    """User profile lookup by Bitbucket account_id or uuid, or ``None`` on 404."""
    return await _request_dict(
        http,
        f"{API_BASE}/users/{_seg(account_id)}",
        allow_not_found=True,
    )


__all__ = (
    "API_BASE",
    "HTML_BASE",
    "diffstat_commits",
    "fetch_viewer_email",
    "get_branch",
    "get_file_content",
    "get_repo",
    "get_user",
    "list_group_members",
    "list_issue_comments",
    "list_issues",
    "list_pr_comments",
    "list_pull_requests",
    "list_repo_group_permissions",
    "list_repo_tree",
    "list_repo_user_permissions",
    "list_workspace_repos",
)
