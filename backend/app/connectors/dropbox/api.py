"""Thin Dropbox HTTP API v2 helpers — plain httpx, no vendor SDK (ADR-0019 §4/§5).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to ``www.dropbox.com``, ``api.dropboxapi.com``,
and ``content.dropboxapi.com``) and returns plain dict/bytes projections of
Dropbox HTTP API v2 responses; nothing vendor-typed escapes to callers
(ADR-0004).

Endpoints used (all read-only):

* ``POST https://api.dropboxapi.com/2/users/get_current_account`` — post-exchange
  identity & health probe;
* ``POST https://api.dropboxapi.com/2/files/list_folder/get_latest_cursor`` —
  pre-enumeration baseline cursor capture;
* ``POST https://api.dropboxapi.com/2/files/list_folder`` +
  ``/2/files/list_folder/continue`` — full and incremental cursor sync;
* ``POST https://api.dropboxapi.com/2/sharing/list_folder_members`` +
  ``/continue`` — shared/team folder membership for ACL mirroring;
* ``POST https://api.dropboxapi.com/2/sharing/list_file_members`` +
  ``/continue`` — individual file membership for ACL mirroring;
* ``POST https://content.dropboxapi.com/2/files/download`` — bounded streaming
  download of supported binary/text files;
* ``POST https://content.dropboxapi.com/2/files/export`` — bounded streaming
  export of Dropbox Paper documents.

No user-supplied URL is ever dialled: every target is constructed from the
pinned host constants below.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Pinned Dropbox API v2 hosts.
API_HOST_BASE = "https://api.dropboxapi.com"
CONTENT_HOST_BASE = "https://content.dropboxapi.com"
WEB_HOST_BASE = "https://www.dropbox.com"

# Bounded 429 handling: attempts and ceiling on server-suggested backoff.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Upper bound on paginated pages per single API list call (defensive guard).
_MAX_PAGINATION_PAGES = 200

# Page size for sharing member listings.
_MEMBERS_LIMIT = 100

# Stream chunk size for bounded downloads/exports.
_STREAM_CHUNK_BYTES = 64 * 1024


def _path_root_headers(namespace_id: str | None) -> dict[str, str]:
    """Optional Dropbox Business team-namespace header (``Dropbox-API-Path-Root``)."""
    if not namespace_id:
        return {}
    header_val = json.dumps(
        {".tag": "namespace_id", "namespace_id": namespace_id},
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return {"Dropbox-API-Path-Root": header_val}


def _retry_after_seconds(response: httpx.Response) -> float:
    raw = response.headers.get("Retry-After", "1")
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 1.0
    return max(0.0, min(seconds, _MAX_RETRY_AFTER_SECONDS))


def _is_cursor_reset_response(response: httpx.Response) -> bool:
    """True when Dropbox signals an expired/invalidated ``list_folder`` cursor.

    Dropbox API v2 returns HTTP 409 with ``{"error": {".tag": "reset"}, ...}``
    (or ``error_summary`` starting with ``reset``) when a cursor can no longer
    be replayed and a full resync is required. HTTP 410 is treated identically.
    """
    if response.status_code == 410:
        return True
    if response.status_code != 409:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, Mapping):
        return False
    summary = body.get("error_summary")
    if isinstance(summary, str) and summary.startswith("reset"):
        return True
    error = body.get("error")
    if isinstance(error, Mapping):
        if error.get(".tag") == "reset":
            return True
        path_err = error.get("path")
        if isinstance(path_err, Mapping) and path_err.get(".tag") == "reset":
            return True
    return False


async def _rpc_post(
    http: httpx.AsyncClient,
    endpoint: str,
    payload: Mapping[str, object] | None = None,
    *,
    namespace_id: str | None = None,
    check_cursor_reset: bool = False,
) -> dict[str, Any]:
    """One guarded Dropbox RPC POST with bounded 429 retry and typed errors."""
    url = f"{API_HOST_BASE}{endpoint}"
    headers = _path_root_headers(namespace_id)
    last_status = 0

    for attempt in range(_MAX_ATTEMPTS):
        try:
            if payload is None:
                response = await http.post(url, headers=headers or None)
            else:
                response = await http.post(url, json=dict(payload), headers=headers or None)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"dropbox api unreachable: {type(exc).__name__}",
                code="dropbox_unreachable",
            ) from exc

        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue

        if check_cursor_reset and _is_cursor_reset_response(response):
            raise CursorExpiredError("dropbox list_folder cursor reset or expired")

        if response.status_code >= 400:
            raise ConnectorError(
                f"dropbox api returned {response.status_code}",
                code="dropbox_api_error",
            )

        try:
            parsed = response.json()
        except ValueError as exc:
            raise ConnectorError(
                "dropbox api returned a non-JSON body",
                code="dropbox_api_error",
            ) from exc

        if not isinstance(parsed, dict):
            raise ConnectorError(
                "dropbox api returned an unexpected shape",
                code="dropbox_api_error",
            )
        return parsed

    raise ConnectorError(
        f"dropbox api rate limited ({last_status})",
        code="dropbox_rate_limited",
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


async def _content_stream_post(
    http: httpx.AsyncClient,
    endpoint: str,
    api_arg: Mapping[str, object],
    *,
    max_bytes: int,
    namespace_id: str | None = None,
) -> bytes | None:
    """Stream one guarded Dropbox content POST under ``max_bytes``; ``None`` = over cap."""
    url = f"{CONTENT_HOST_BASE}{endpoint}"
    headers = {
        **_path_root_headers(namespace_id),
        "Dropbox-API-Arg": json.dumps(dict(api_arg), separators=(",", ":"), ensure_ascii=True),
    }
    last_status = 0

    for attempt in range(_MAX_ATTEMPTS):
        try:
            async with http.stream("POST", url, headers=headers) as response:
                if response.status_code == 429:
                    last_status = 429
                    if attempt < _MAX_ATTEMPTS - 1:
                        await asyncio.sleep(_retry_after_seconds(response))
                    continue
                if response.status_code >= 400:
                    raise ConnectorError(
                        f"dropbox content api returned {response.status_code}",
                        code="dropbox_api_error",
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
                f"dropbox content api unreachable: {type(exc).__name__}",
                code="dropbox_unreachable",
            ) from exc

    raise ConnectorError(
        f"dropbox content api rate limited ({last_status})",
        code="dropbox_rate_limited",
    )


async def get_current_account(http: httpx.AsyncClient) -> dict[str, Any]:
    """Fetch authenticated Dropbox account metadata via ``users/get_current_account``."""
    return await _rpc_post(http, "/2/users/get_current_account", payload=None)


async def fetch_account_email(http: httpx.AsyncClient) -> str | None:
    """Return the authenticated Dropbox account's verified email, or ``None``."""
    payload = await get_current_account(http)
    if payload.get("email_verified") is False:
        return None
    email = payload.get("email")
    return email if isinstance(email, str) and email else None


def _list_folder_args(path: str) -> dict[str, object]:
    return {
        "path": path,
        "recursive": True,
        "include_deleted": True,
        "include_has_explicit_shared_members": True,
        "include_mounted_folders": True,
    }


async def get_latest_cursor(
    http: httpx.AsyncClient,
    *,
    path: str,
    namespace_id: str | None = None,
) -> str:
    """Capture a baseline ``list_folder`` cursor before full enumeration."""
    payload = await _rpc_post(
        http,
        "/2/files/list_folder/get_latest_cursor",
        payload=_list_folder_args(path),
        namespace_id=namespace_id,
    )
    cursor = payload.get("cursor")
    if not isinstance(cursor, str) or not cursor:
        raise ConnectorError(
            "dropbox get_latest_cursor returned no cursor",
            code="dropbox_api_error",
        )
    return cursor


async def list_folder_continue_page(
    http: httpx.AsyncClient,
    *,
    cursor: str,
    namespace_id: str | None = None,
) -> dict[str, Any]:
    """Fetch ONE page of ``files/list_folder/continue`` changes."""
    payload = await _rpc_post(
        http,
        "/2/files/list_folder/continue",
        payload={"cursor": cursor},
        namespace_id=namespace_id,
        check_cursor_reset=True,
    )
    next_cursor = payload.get("cursor")
    if not isinstance(next_cursor, str) or not next_cursor:
        raise ConnectorError(
            "dropbox list_folder/continue returned no cursor",
            code="dropbox_api_error",
        )
    return payload


async def list_folder(
    http: httpx.AsyncClient,
    *,
    path: str,
    namespace_id: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Enumerate all entries under ``path``, draining ``list_folder/continue``."""
    payload = await _rpc_post(
        http,
        "/2/files/list_folder",
        payload=_list_folder_args(path),
        namespace_id=namespace_id,
    )
    entries: list[dict[str, Any]] = []
    for _ in range(_MAX_PAGINATION_PAGES):
        raw_entries = payload.get("entries")
        if not isinstance(raw_entries, list):
            raise ConnectorError(
                "dropbox list_folder returned non-list entries",
                code="dropbox_api_error",
            )
        entries.extend(item for item in raw_entries if isinstance(item, dict))
        cursor = payload.get("cursor")
        if not isinstance(cursor, str) or not cursor:
            raise ConnectorError(
                "dropbox list_folder returned no cursor",
                code="dropbox_api_error",
            )
        if not payload.get("has_more"):
            return entries, cursor
        payload = await list_folder_continue_page(
            http,
            cursor=cursor,
            namespace_id=namespace_id,
        )
    raise ConnectorError(
        "dropbox list_folder pagination exceeded safety limit",
        code="dropbox_api_error",
    )


async def _paginate_members(
    http: httpx.AsyncClient,
    *,
    first_endpoint: str,
    continue_endpoint: str,
    first_payload: Mapping[str, object],
) -> dict[str, list[dict[str, Any]]]:
    """Collect paginated ``users`` / ``groups`` / ``invitees`` member listings."""
    users: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    invitees: list[dict[str, Any]] = []

    payload = await _rpc_post(http, first_endpoint, payload=first_payload)
    for _ in range(_MAX_PAGINATION_PAGES):
        for bucket_name, target in (
            ("users", users),
            ("groups", groups),
            ("invitees", invitees),
        ):
            raw_bucket = payload.get(bucket_name)
            if isinstance(raw_bucket, list):
                target.extend(item for item in raw_bucket if isinstance(item, dict))
        cursor = payload.get("cursor")
        if not isinstance(cursor, str) or not cursor:
            return {"users": users, "groups": groups, "invitees": invitees}
        payload = await _rpc_post(http, continue_endpoint, payload={"cursor": cursor})

    raise ConnectorError(
        "dropbox sharing members pagination exceeded safety limit",
        code="dropbox_api_error",
    )


async def list_folder_members(
    http: httpx.AsyncClient,
    *,
    shared_folder_id: str,
) -> dict[str, list[dict[str, Any]]]:
    """List all members of ``shared_folder_id`` (users, groups, invitees)."""
    return await _paginate_members(
        http,
        first_endpoint="/2/sharing/list_folder_members",
        continue_endpoint="/2/sharing/list_folder_members/continue",
        first_payload={"shared_folder_id": shared_folder_id, "limit": _MEMBERS_LIMIT},
    )


async def list_file_members(
    http: httpx.AsyncClient,
    *,
    file_id: str,
) -> dict[str, list[dict[str, Any]]]:
    """List effective members of a single shared file (users, groups, invitees)."""
    return await _paginate_members(
        http,
        first_endpoint="/2/sharing/list_file_members",
        continue_endpoint="/2/sharing/list_file_members/continue",
        first_payload={
            "file": file_id,
            "include_inherited": True,
            "limit": _MEMBERS_LIMIT,
        },
    )


async def download_file(
    http: httpx.AsyncClient,
    *,
    file_path_or_id: str,
    max_bytes: int,
    namespace_id: str | None = None,
) -> bytes | None:
    """Download one file under ``max_bytes``; returns ``None`` if over cap."""
    return await _content_stream_post(
        http,
        "/2/files/download",
        {"path": file_path_or_id},
        max_bytes=max_bytes,
        namespace_id=namespace_id,
    )


async def export_file(
    http: httpx.AsyncClient,
    *,
    file_path_or_id: str,
    export_format: str,
    max_bytes: int,
    namespace_id: str | None = None,
) -> bytes | None:
    """Export one Dropbox Paper / cloud document under ``max_bytes``; ``None`` = over cap."""
    return await _content_stream_post(
        http,
        "/2/files/export",
        {"path": file_path_or_id, "export_format": export_format},
        max_bytes=max_bytes,
        namespace_id=namespace_id,
    )


def _extract_access_tag(entry: Mapping[str, object]) -> str | None:
    access_type = entry.get("access_type")
    if isinstance(access_type, Mapping):
        tag = access_type.get(".tag")
        if isinstance(tag, str) and tag:
            return tag
    role = entry.get("role")
    return role if isinstance(role, str) and role else None


def normalize_member_permissions(
    members: Mapping[str, object],
) -> list[dict[str, object]]:
    """Normalize Dropbox ``list_{folder,file}_members`` output into ``acl.map_acl``'s shape."""
    normalized: list[dict[str, object]] = []

    raw_users = members.get("users")
    if isinstance(raw_users, list):
        for item in raw_users:
            if not isinstance(item, Mapping):
                continue
            user = item.get("user")
            email = user.get("email") if isinstance(user, Mapping) else item.get("email")
            entry: dict[str, object] = {
                "type": "user",
                "role": _extract_access_tag(item),
                "email": email,
                "inherited": bool(item.get("is_inherited", False)),
            }
            for flag in (
                "deleted",
                "revoked",
                "is_deleted",
                "active",
                "expirationTime",
                "expires_at",
                "expires",
                "view",
            ):
                if flag in item:
                    entry[flag] = item[flag]
                elif isinstance(user, Mapping) and flag in user:
                    entry[flag] = user[flag]
            normalized.append(entry)

    raw_groups = members.get("groups")
    if isinstance(raw_groups, list):
        for item in raw_groups:
            if not isinstance(item, Mapping):
                continue
            group = item.get("group")
            group_id = group.get("group_id") if isinstance(group, Mapping) else None
            group_name = group.get("group_name") if isinstance(group, Mapping) else None
            normalized.append(
                {
                    "type": "group",
                    "role": _extract_access_tag(item),
                    "group_id": group_id,
                    "group_name": group_name,
                    "inherited": bool(item.get("is_inherited", False)),
                }
            )

    raw_invitees = members.get("invitees")
    if isinstance(raw_invitees, list):
        for item in raw_invitees:
            if not isinstance(item, Mapping):
                continue
            invitee = item.get("invitee")
            email = invitee.get("email") if isinstance(invitee, Mapping) else None
            normalized.append(
                {
                    "type": "invitee",
                    "role": _extract_access_tag(item),
                    "email": email,
                    "inherited": bool(item.get("is_inherited", False)),
                }
            )

    return normalized


__all__ = (
    "API_HOST_BASE",
    "CONTENT_HOST_BASE",
    "WEB_HOST_BASE",
    "download_file",
    "export_file",
    "fetch_account_email",
    "get_current_account",
    "get_latest_cursor",
    "list_file_members",
    "list_folder",
    "list_folder_continue_page",
    "list_folder_members",
    "normalize_member_permissions",
)
