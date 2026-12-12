"""The SharePoint Online connector — read-only sync, ACL mirroring & Graph delta sync.

Issue #956, ADR-0019 §2/§3/§5. The single module boundary that talks to
SharePoint Online / Microsoft Graph (ADR-0004): plain httpx against Microsoft
Graph v1.0 over the framework's guarded, authenticated ``run.http`` — no vendor
SDK, no vault/DB/config-secret access from connector code (ADR-0019 §4
prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Microsoft Entra ID OAuth 2.0 endpoints + pinned host set
  (``login.microsoftonline.com``, ``graph.microsoft.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe
  (``GET /v1.0/me``);
* ``browse_sites(run, ...)`` / ``browse_libraries(run, ...)`` — paginated
  discovery of permitted SharePoint sites and document libraries;
* ``sync(source, run)`` — full read-only enumeration of configured sites,
  selected document libraries, and optional folder scopes via
  ``/drives/{drive_id}/root/delta``, capturing Graph ``@odata.deltaLink`` +
  library permission digests as the baseline cursor;
* ``fetch_changes(source, cursor, run)`` — incremental ``/root/delta`` replay
  yielding atomic :class:`SyncPage` batches, handling updates, renames,
  deletions (``@removed`` / ``deleted`` tombstones), moves out of selected
  folder scope, site/library/folder permission-change cascades
  (``stale_scope_ids`` + budget-bounded descendant re-examination), unique file
  permissions / broken inheritance, and fail-closed ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed SharePoint permission inheritance &
  broken-inheritance ACL mirroring (:mod:`app.connectors.sharepoint.acl`).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from types import MappingProxyType
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx

from app.connectors.base import (
    AclMappingContext,
    ConnectorConfigError,
    ConnectorError,
    ConnectorHealth,
    ConnectorRun,
    CursorExpiredError,
    FetchedDoc,
    FullSyncResult,
    PageIntegrity,
    SourceAcl,
    SyncPage,
)
from app.connectors.oauth import OAuthSpec
from app.connectors.sharepoint import api
from app.connectors.sharepoint.acl import map_acl as _map_acl_impl
from app.core.logging import get_logger
from app.domain.entities import Source

# Validation patterns preventing path traversal, query injection, and SSRF.
# Graph SharePoint site IDs look like ``contoso.sharepoint.com,<guid>,<guid>``
# or plain alphanumeric identifiers.
_SITE_ID_RE = re.compile(r"^[A-Za-z0-9_.,-]{1,256}$")
# Graph drive IDs (e.g. ``b!abc123_XYZ-9``) and driveItem IDs.
_DRIVE_OR_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9_!.-]{1,256}$")

# Whitespace normalization for extracted HTML / plain text files.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Supported binary formats passed through to Lumen's ingestion pipeline (#21).
_BINARY_MIMES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
)

_BINARY_EXT_MIMES = MappingProxyType(
    {
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
)

# Text-extractable formats converted directly to readable text.
_TEXT_MIMES = frozenset(
    {
        "text/plain",
        "text/markdown",
        "text/csv",
        "text/html",
        "application/json",
    }
)

_TEXT_EXT_MIMES = MappingProxyType(
    {
        "txt": "text/plain",
        "md": "text/markdown",
        "markdown": "text/markdown",
        "csv": "text/csv",
        "json": "application/json",
        "html": "text/html",
        "htm": "text/html",
    }
)

# Tags whose contents are excluded when extracting HTML files.
_SKIP_HTML_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_BLOCK_HTML_TAGS = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"})

# Document library driveType in Microsoft Graph SharePoint API.
_DOCUMENT_LIBRARY_DRIVE_TYPE = "documentLibrary"

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "site_ids",
        "drive_ids",
        "folder_ids",
        "folder_paths",
        "collection_id",
    }
)

# Bounded ACL-fetch retries per item (ADR-0019 §2 fail closed).
_ACL_FETCH_ATTEMPTS = 2

# Cascade re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Upper bound on folder recursion depth during cascade walks (cycle guard).
_MAX_FOLDER_DEPTH = 64

# Maximum length for a single normalized folder path prefix.
_MAX_FOLDER_PATH_LEN = 512

# Cursor schema version.
_CURSOR_VERSION = 1


class _AclUnavailable(Exception):
    """An item's permissions could not be fetched (fail closed, ADR-0019 §2)."""


@dataclass(frozen=True, slots=True)
class _SharePointConfig:
    """Validated SharePoint Online source configuration."""

    site_ids: tuple[str, ...]
    drive_ids: tuple[str, ...] | None
    folder_ids: tuple[str, ...] | None
    folder_paths: tuple[str, ...] | None


@dataclass(slots=True)
class _DriveAncestry:
    """Call-local parent-folder map for one drive during a sync or delta run."""

    parent_of: dict[str, str] = field(default_factory=dict)
    path_of: dict[str, str] = field(default_factory=dict)
    root_id: str | None = None

    def register_item(self, item: Mapping[str, Any]) -> None:
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            return
        if "root" in item:
            self.root_id = item_id
            self.path_of[item_id] = "/"
            return
        parent_ref = item.get("parentReference")
        parent_id: str | None = None
        parent_path: str | None = None
        if isinstance(parent_ref, Mapping):
            raw_pid = parent_ref.get("id")
            if isinstance(raw_pid, str) and raw_pid:
                parent_id = raw_pid
                self.parent_of[item_id] = raw_pid
            parent_path = _extract_drive_relative_path(parent_ref.get("path"))
        name = item.get("name")
        if isinstance(name, str) and name.strip():
            if parent_path is not None:
                joined = f"{parent_path.rstrip('/')}/{name.strip()}"
                self.path_of[item_id] = joined if joined.startswith("/") else f"/{joined}"
            elif parent_id is not None and parent_id in self.path_of:
                base = self.path_of[parent_id].rstrip("/")
                self.path_of[item_id] = f"{base}/{name.strip()}" if base else f"/{name.strip()}"

    def ancestor_folder_ids(self, item: Mapping[str, Any]) -> tuple[str, ...]:
        """Return all known ancestor folder IDs (excluding root sentinel) up to depth cap."""
        parent_ref = item.get("parentReference")
        start_parent = (
            parent_ref.get("id")
            if isinstance(parent_ref, Mapping) and isinstance(parent_ref.get("id"), str)
            else None
        )
        ancestors: list[str] = []
        visited: set[str] = set()
        current = start_parent
        while current and current not in visited and len(ancestors) < _MAX_FOLDER_DEPTH:
            visited.add(current)
            if current != self.root_id and current != "root":
                ancestors.append(current)
            current = self.parent_of.get(current)
        return tuple(ancestors)

    def parent_path_for(self, item: Mapping[str, Any]) -> str | None:
        parent_ref = item.get("parentReference")
        if isinstance(parent_ref, Mapping):
            extracted = _extract_drive_relative_path(parent_ref.get("path"))
            if extracted is not None:
                return extracted
            raw_pid = parent_ref.get("id")
            if isinstance(raw_pid, str) and raw_pid in self.path_of:
                return self.path_of[raw_pid]
        return None


class _HtmlTextExtractor(HTMLParser):
    """Extract clean plain text from HTML files (call-local, P3 compliant)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _SKIP_HTML_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and lower in _BLOCK_HTML_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _SKIP_HTML_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def _normalize_ws(text: str) -> str:
    collapsed = _WS_RUN.sub(" ", text)
    collapsed = _BLANK_LINES.sub("\n\n", collapsed)
    return "\n".join(line.strip() for line in collapsed.splitlines()).strip()


def _extract_html_text(raw_html: str) -> str:
    parser = _HtmlTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return _normalize_ws(parser.text())


def _normalize_folder_path(raw: object) -> str:
    """Validate and normalize a library-relative folder path prefix."""
    if not isinstance(raw, str):
        raise ConnectorConfigError("each folder_paths entry must be a string")
    trimmed = raw.strip()
    if not trimmed or len(trimmed) > _MAX_FOLDER_PATH_LEN:
        raise ConnectorConfigError(f"invalid sharepoint folder_path {raw!r}")
    if "\\" in trimmed or "?" in trimmed or "#" in trimmed or "\x00" in trimmed:
        raise ConnectorConfigError(f"invalid characters in sharepoint folder_path {raw!r}")
    segments = [seg for seg in trimmed.split("/") if seg]
    if not segments:
        raise ConnectorConfigError("folder_paths entries must name a non-root folder")
    for seg in segments:
        if seg in {".", ".."} or any(ord(ch) < 32 for ch in seg):
            raise ConnectorConfigError(f"invalid path segment in sharepoint folder_path {raw!r}")
    return "/" + "/".join(segments)


def _extract_drive_relative_path(raw_path: object) -> str | None:
    """Normalize Graph ``parentReference.path`` (e.g. ``/drives/{id}/root:/Eng/Specs``)."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    text = raw_path.strip()
    marker = "root:"
    if marker in text:
        after = text.split(marker, 1)[1]
        decoded = unquote(after).strip()
        if not decoded or decoded == "/":
            return "/"
        return "/" + "/".join(seg for seg in decoded.split("/") if seg)
    if text.startswith("/"):
        return "/" + "/".join(seg for seg in text.split("/") if seg)
    return None


def _path_matches_prefixes(parent_path: str | None, prefixes: tuple[str, ...]) -> bool:
    """True when ``parent_path`` equals or is nested under one of ``prefixes``."""
    if parent_path is None:
        return False
    norm_parent = parent_path.rstrip("/").casefold()
    for prefix in prefixes:
        norm_prefix = prefix.rstrip("/").casefold()
        if norm_parent == norm_prefix or norm_parent.startswith(norm_prefix + "/"):
            return True
    return False


def _parse_id_list(
    raw: object,
    *,
    field_name: str,
    pattern: re.Pattern[str],
    required: bool,
) -> tuple[str, ...] | None:
    if raw is None:
        if required:
            raise ConnectorConfigError(f"{field_name} must be a non-empty list of SharePoint IDs")
        return None
    if not isinstance(raw, list) or not raw:
        raise ConnectorConfigError(f"{field_name} must be a non-empty list of SharePoint IDs")
    seen: set[str] = set()
    normalized: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ConnectorConfigError(f"each {field_name} entry must be a string")
        cleaned = item.strip()
        if not cleaned or ".." in cleaned or not pattern.match(cleaned):
            raise ConnectorConfigError(f"invalid sharepoint {field_name} entry {item!r}")
        if cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    return tuple(normalized)


def _parse_config(config: Mapping[str, object]) -> _SharePointConfig:
    """Validate and parse SharePoint connector config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown sharepoint config keys: {', '.join(unknown)}")

    site_ids = _parse_id_list(
        config.get("site_ids"),
        field_name="site_ids",
        pattern=_SITE_ID_RE,
        required=True,
    )
    assert site_ids is not None

    drive_ids = _parse_id_list(
        config.get("drive_ids"),
        field_name="drive_ids",
        pattern=_DRIVE_OR_ITEM_ID_RE,
        required=False,
    )

    folder_ids = _parse_id_list(
        config.get("folder_ids"),
        field_name="folder_ids",
        pattern=_DRIVE_OR_ITEM_ID_RE,
        required=False,
    )

    raw_paths = config.get("folder_paths")
    folder_paths: tuple[str, ...] | None = None
    if raw_paths is not None:
        if not isinstance(raw_paths, list) or not raw_paths:
            raise ConnectorConfigError("folder_paths must be a non-empty list of folder paths")
        seen_paths: set[str] = set()
        normalized_paths: list[str] = []
        for entry in raw_paths:
            norm = _normalize_folder_path(entry)
            key = norm.casefold()
            if key not in seen_paths:
                seen_paths.add(key)
                normalized_paths.append(norm)
        folder_paths = tuple(normalized_paths)

    return _SharePointConfig(
        site_ids=site_ids,
        drive_ids=drive_ids,
        folder_ids=folder_ids,
        folder_paths=folder_paths,
    )


def _parse_iso_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _is_valid_https_url(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    parsed = urlsplit(value.strip())
    return parsed.scheme == "https" and bool(parsed.hostname) and "@" not in parsed.netloc


def _item_deep_link(
    item: Mapping[str, Any],
    *,
    site: Mapping[str, Any],
    drive_id: str,
    item_id: str,
) -> str:
    """Return SharePoint ``webUrl`` deep link, or a safe canonical HTTPS fallback."""
    web_url = item.get("webUrl")
    if _is_valid_https_url(web_url):
        assert isinstance(web_url, str)
        return web_url.strip()
    site_url = site.get("webUrl")
    if _is_valid_https_url(site_url):
        assert isinstance(site_url, str)
        base = site_url.strip().rstrip("/")
        return f"{base}#drive={quote(drive_id, safe='')}&item={quote(item_id, safe='')}"
    return (
        f"https://graph.microsoft.com/v1.0/drives/"
        f"{quote(drive_id, safe='')}/items/{quote(item_id, safe='')}"
    )


def _item_external_id(drive_id: str, item_id: str) -> str:
    return f"item:{drive_id}:{item_id}"


def _drive_key(site_id: str, drive_id: str) -> str:
    return f"{site_id}|{drive_id}"


def _site_scope_id(site_id: str) -> str:
    return f"site:{site_id}"


def _drive_scope_id(drive_id: str) -> str:
    return f"drive:{drive_id}"


def _folder_scope_id(drive_id: str, folder_id: str) -> str:
    return f"folder:{drive_id}:{folder_id}"


def _is_deleted_item(item: Mapping[str, Any]) -> bool:
    return "@removed" in item or item.get("deleted") is not None


def _is_folder_item(item: Mapping[str, Any]) -> bool:
    return "folder" in item or "root" in item


def _is_file_item(item: Mapping[str, Any]) -> bool:
    return "file" in item and not _is_folder_item(item)


def _item_has_unique_permissions(item: Mapping[str, Any]) -> bool:
    return (
        item.get("hasUniquePermissions") is True or item.get("inheritedPermissionsDisabled") is True
    )


def _item_in_folder_scope(
    item: Mapping[str, Any],
    *,
    ancestry: _DriveAncestry,
    cfg: _SharePointConfig,
) -> bool:
    """Check whether a file falls inside configured ``folder_ids`` / ``folder_paths``."""
    if cfg.folder_ids is not None:
        allowed_ids = set(cfg.folder_ids)
        ancestors = ancestry.ancestor_folder_ids(item)
        if not any(anc in allowed_ids for anc in ancestors):
            return False
    if cfg.folder_paths is not None:
        parent_path = ancestry.parent_path_for(item)
        if not _path_matches_prefixes(parent_path, cfg.folder_paths):
            return False
    return True


def _resolve_file_mime_and_kind(item: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Return ``(mime_type, kind)`` where ``kind`` is ``'binary'``, ``'text'``, or ``None``."""
    file_facet = item.get("file")
    mime: str | None = None
    if isinstance(file_facet, Mapping):
        raw_mime = file_facet.get("mimeType")
        if isinstance(raw_mime, str) and raw_mime.strip():
            mime = raw_mime.split(";", 1)[0].strip().lower()

    if mime in _BINARY_MIMES:
        return mime, "binary"
    if mime in _TEXT_MIMES:
        return mime, "text"

    # Fall back to filename extension when Graph omits or sends generic mimeType.
    raw_name = item.get("name")
    if isinstance(raw_name, str) and "." in raw_name:
        ext = raw_name.rsplit(".", 1)[-1].strip().lower()
        if ext in _BINARY_EXT_MIMES:
            return _BINARY_EXT_MIMES[ext], "binary"
        if ext in _TEXT_EXT_MIMES:
            return _TEXT_EXT_MIMES[ext], "text"
    return None, None


def _compute_permissions_hash(permissions: list[dict[str, Any]]) -> str:
    """Deterministic SHA-256 digest of a site/library permission list for cascade detection."""
    canonical_rows = sorted(
        json.dumps(entry, separators=(",", ":"), sort_keys=True) for entry in permissions
    )
    payload = json.dumps(canonical_rows, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _encode_cursor(
    cfg: _SharePointConfig,
    drives: Mapping[str, Mapping[str, str | None]],
) -> str:
    ordered_drives: dict[str, dict[str, str | None]] = {}
    for key in sorted(drives):
        state = drives[key]
        ordered_drives[key] = {
            "delta_link": state.get("delta_link"),
            "root_id": state.get("root_id"),
            "drive_perm_hash": state.get("drive_perm_hash"),
        }
    return json.dumps(
        {
            "v": _CURSOR_VERSION,
            "sites": list(cfg.site_ids),
            "drive_ids": list(cfg.drive_ids) if cfg.drive_ids is not None else None,
            "folder_ids": list(cfg.folder_ids) if cfg.folder_ids is not None else None,
            "folder_paths": list(cfg.folder_paths) if cfg.folder_paths is not None else None,
            "drives": ordered_drives,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(cursor: str, *, cfg: _SharePointConfig) -> dict[str, dict[str, str | None]]:
    """Decode and validate a SharePoint cursor; raises CursorExpiredError on mismatch."""
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("sharepoint cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("sharepoint cursor version mismatch")

    if parsed.get("sites") != list(cfg.site_ids):
        raise CursorExpiredError("sharepoint cursor site scope changed")
    expected_drives = list(cfg.drive_ids) if cfg.drive_ids is not None else None
    if parsed.get("drive_ids") != expected_drives:
        raise CursorExpiredError("sharepoint cursor library scope changed")
    expected_folder_ids = list(cfg.folder_ids) if cfg.folder_ids is not None else None
    if parsed.get("folder_ids") != expected_folder_ids:
        raise CursorExpiredError("sharepoint cursor folder_ids scope changed")
    expected_folder_paths = list(cfg.folder_paths) if cfg.folder_paths is not None else None
    if parsed.get("folder_paths") != expected_folder_paths:
        raise CursorExpiredError("sharepoint cursor folder_paths scope changed")

    raw_drives = parsed.get("drives")
    if not isinstance(raw_drives, dict):
        raise CursorExpiredError("sharepoint cursor missing drives map")

    decoded: dict[str, dict[str, str | None]] = {}
    for key, value in raw_drives.items():
        if not isinstance(key, str) or "|" not in key or not isinstance(value, dict):
            raise CursorExpiredError("sharepoint cursor contains malformed drive state")
        delta_link = value.get("delta_link")
        if delta_link is not None:
            if not isinstance(delta_link, str) or not delta_link:
                raise CursorExpiredError("sharepoint cursor has invalid delta_link")
            api.validate_graph_url(delta_link, as_cursor=True)
        root_id = value.get("root_id")
        if root_id is not None and not isinstance(root_id, str):
            raise CursorExpiredError("sharepoint cursor has invalid root_id")
        perm_hash = value.get("drive_perm_hash")
        if perm_hash is not None and not isinstance(perm_hash, str):
            raise CursorExpiredError("sharepoint cursor has invalid drive_perm_hash")
        decoded[key] = {
            "delta_link": delta_link,
            "root_id": root_id,
            "drive_perm_hash": perm_hash,
        }
    return decoded


@dataclass(frozen=True, eq=False, repr=False)
class SharePointConnector:
    """Managed read-only SharePoint Online connector (Issue #956, ADR-0019)."""

    name = "sharepoint"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise SharePoint source config (INV-8)."""
        parsed = _parse_config(config)
        out: dict[str, object] = {
            "site_ids": list(parsed.site_ids),
        }
        if parsed.drive_ids is not None:
            out["drive_ids"] = list(parsed.drive_ids)
        if parsed.folder_ids is not None:
            out["folder_ids"] = list(parsed.folder_ids)
        if parsed.folder_paths is not None:
            out["folder_paths"] = list(parsed.folder_paths)
        return out

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Microsoft Entra ID OAuth 2.0 endpoints + pinned host set (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
            token_url="https://login.microsoftonline.com/common/oauth2/v2.0/token",
            scopes=(
                "Sites.Read.All",
                "Files.Read.All",
                "User.Read",
                "offline_access",
            ),
            client_id=get_settings().sharepoint_oauth_client_id,
            client_secret=get_settings().sharepoint_oauth_client_secret,
            allowed_hosts=("login.microsoftonline.com", "graph.microsoft.com"),
            extra_authorize_params={
                "prompt": "consent",
                "response_mode": "query",
            },
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange Entra ID identity probe (``GET /v1.0/me``)."""
        return await api.fetch_me_email(http)

    # --- paginated site & library discovery ---------------------------------

    @classmethod
    async def browse_sites(
        cls,
        run: ConnectorRun,
        *,
        search: str = "*",
        top: int = 50,
        page_url: str | None = None,
    ) -> tuple[tuple[dict[str, str], ...], str | None]:
        """Browse permitted SharePoint sites with pagination (stable IDs)."""
        raw_sites, next_link = await api.list_sites_page(
            run.http, search=search, top=top, page_url=page_url
        )
        results: list[dict[str, str]] = []
        for site in raw_sites:
            site_id = site.get("id")
            if not isinstance(site_id, str) or not site_id.strip():
                continue
            display = site.get("displayName") or site.get("name") or site_id
            web_url = site.get("webUrl")
            results.append(
                {
                    "id": site_id.strip(),
                    "display_name": str(display).strip() if isinstance(display, str) else site_id,
                    "web_url": web_url.strip()
                    if _is_valid_https_url(web_url) and isinstance(web_url, str)
                    else "",
                }
            )
        return tuple(results), next_link

    @classmethod
    async def browse_libraries(
        cls,
        run: ConnectorRun,
        *,
        site_id: str,
        top: int = 50,
        page_url: str | None = None,
    ) -> tuple[tuple[dict[str, str], ...], str | None]:
        """Browse document libraries within ``site_id`` with pagination (stable IDs)."""
        cleaned_site = site_id.strip()
        if not cleaned_site or ".." in cleaned_site or not _SITE_ID_RE.match(cleaned_site):
            raise ConnectorConfigError(f"invalid sharepoint site_id {site_id!r}")
        raw_drives, next_link = await api.list_site_drives_page(
            run.http, site_id=cleaned_site, top=top, page_url=page_url
        )
        results: list[dict[str, str]] = []
        for drive in raw_drives:
            drive_type = drive.get("driveType", _DOCUMENT_LIBRARY_DRIVE_TYPE)
            if drive_type != _DOCUMENT_LIBRARY_DRIVE_TYPE:
                continue
            drive_id = drive.get("id")
            if not isinstance(drive_id, str) or not drive_id.strip():
                continue
            name = drive.get("name") or drive_id
            web_url = drive.get("webUrl")
            results.append(
                {
                    "id": drive_id.strip(),
                    "name": str(name).strip() if isinstance(name, str) else drive_id,
                    "drive_type": str(drive_type),
                    "web_url": web_url.strip()
                    if _is_valid_https_url(web_url) and isinstance(web_url, str)
                    else "",
                }
            )
        return tuple(results), next_link

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed SharePoint effective-read & broken-inheritance mapper."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe (``GET /v1.0/me``); reports faults, never raises."""
        try:
            email = await api.fetch_me_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of configured SharePoint sites & libraries.

        Drains each selected document library's ``/root/delta`` feed to index
        in-scope files with mirrored ACLs and captures the terminal
        ``@odata.deltaLink`` + library permission digest as the baseline cursor.
        """
        from app.core.config import get_settings

        cap = get_settings().sharepoint_fetch_max_bytes
        cfg = _parse_config(source.config)
        effective_ctx = cls._effective_ctx(run.acl_context)

        docs: list[FetchedDoc] = []
        skipped = 0
        drive_states: dict[str, dict[str, str | None]] = {}

        for site_id in cfg.site_ids:
            site = await api.get_site(run.http, site_id=site_id)
            drives = cls._filter_drives(
                await api.list_site_drives(run.http, site_id=site_id), cfg=cfg
            )

            for drive in drives:
                drive_id = drive.get("id")
                if not isinstance(drive_id, str) or not drive_id:
                    skipped += 1
                    continue

                raw_items, delta_link = await cls._drain_initial_drive_delta(
                    run.http, drive_id=drive_id
                )

                # Deduplicate by item id (Graph delta: latest occurrence wins)
                # and construct call-local folder ancestry for scope chains.
                latest_by_id: dict[str, dict[str, Any]] = {}
                ancestry = _DriveAncestry()
                for item in raw_items:
                    item_id = item.get("id")
                    if not isinstance(item_id, str) or not item_id:
                        continue
                    latest_by_id[item_id] = item
                    if not _is_deleted_item(item):
                        ancestry.register_item(item)

                root_id = ancestry.root_id or "root"
                drive_perm_hash = await cls._fetch_root_permission_hash(
                    run.http, drive_id=drive_id, root_id=root_id
                )

                for item in latest_by_id.values():
                    if _is_deleted_item(item) or not _is_file_item(item):
                        continue
                    if not _item_in_folder_scope(item, ancestry=ancestry, cfg=cfg):
                        continue
                    doc, was_skipped = await cls._build_file_doc(
                        run.http,
                        item=item,
                        site=site,
                        site_id=site_id,
                        drive_id=drive_id,
                        ancestry=ancestry,
                        ctx=effective_ctx,
                        cap=cap,
                    )
                    if doc is not None:
                        docs.append(doc)
                    elif was_skipped:
                        skipped += 1

                drive_states[_drive_key(site_id, drive_id)] = {
                    "delta_link": delta_link,
                    "root_id": root_id,
                    "drive_perm_hash": drive_perm_hash,
                }

        return FullSyncResult(
            docs=tuple(docs),
            baseline_cursor=_encode_cursor(cfg, drive_states),
            skipped_count=skipped,
        )

    # --- incremental sync ----------------------------------------------------

    @classmethod
    async def fetch_changes(
        cls, source: Source, cursor: str, run: ConnectorRun
    ) -> AsyncIterator[SyncPage]:
        """Incremental ``/drives/{drive_id}/root/delta`` replay (ADR-0019 §3).

        Yields one :class:`SyncPage` per delta page so the framework commits
        upserts, ``deleted_external_ids``, ``stale_scope_ids``, and
        ``next_cursor`` atomically. Handles:

        * file creations, edits, renames, and unique permission updates →
          re-mirrored ``upserts``;
        * deleted items (``@removed`` / ``deleted``) & files moved outside the
          selected folder scope → ``deleted_external_ids`` tombstones;
        * removed/revoked document libraries → ``stale_scope_ids`` for the
          removed drive;
        * library-root or folder permission/metadata changes →
          ``stale_scope_ids`` + budget-bounded descendant re-examination;
        * permission fetch failure, cascade enumeration failure, budget
          exhaustion, or malformed/unprovable delta items →
          ``PageIntegrity.INCOMPLETE`` (fail closed);
        * invalid/corrupt/scope-changed/expired (HTTP 410 / Graph syncState
          400) cursor → :class:`CursorExpiredError` before yielding any page.
        """
        from app.core.config import get_settings

        cap = get_settings().sharepoint_fetch_max_bytes
        cfg = _parse_config(source.config)
        effective_ctx = cls._effective_ctx(run.acl_context)
        drive_states = _decode_cursor(cursor, cfg=cfg)
        refetch_budget = _CASCADE_REFETCH_BUDGET
        yielded_any = False
        pending_removed_scopes: set[str] = set()

        for site_id in cfg.site_ids:
            site = await api.get_site(run.http, site_id=site_id)
            drives = cls._filter_drives(
                await api.list_site_drives(run.http, site_id=site_id), cfg=cfg
            )

            active_keys = {
                _drive_key(site_id, str(drv["id"]))
                for drv in drives
                if isinstance(drv.get("id"), str) and drv["id"]
            }
            site_prefix = f"{site_id}|"
            for prev_key in list(drive_states):
                if prev_key.startswith(site_prefix) and prev_key not in active_keys:
                    removed_drive_id = prev_key[len(site_prefix) :]
                    pending_removed_scopes.add(_drive_scope_id(removed_drive_id))
                    del drive_states[prev_key]

            for drive in drives:
                drive_id = drive.get("id")
                if not isinstance(drive_id, str) or not drive_id:
                    continue
                d_key = _drive_key(site_id, drive_id)
                prev_state = drive_states.get(d_key)
                prev_delta_link = prev_state.get("delta_link") if prev_state else None
                prev_root_id = (prev_state.get("root_id") if prev_state else None) or "root"
                prev_perm_hash = prev_state.get("drive_perm_hash") if prev_state else None

                current_perm_hash = await cls._fetch_root_permission_hash(
                    run.http, drive_id=drive_id, root_id=prev_root_id
                )
                drive_perm_changed = (
                    prev_perm_hash is not None
                    and current_perm_hash is not None
                    and prev_perm_hash != current_perm_hash
                )
                drive_perm_unavailable = prev_perm_hash is not None and current_perm_hash is None

                ancestry = _DriveAncestry(root_id=prev_root_id if prev_root_id != "root" else None)
                emitted_external_ids: set[str] = set()
                current_delta_url = prev_delta_link

                for _ in range(api._MAX_PAGINATION_PAGES):
                    items, next_link, delta_link = await api.list_drive_delta_page(
                        run.http, drive_id=drive_id, delta_url=current_delta_url
                    )

                    upserts: list[FetchedDoc] = []
                    deleted: set[str] = set()
                    stale_scopes: set[str] = set(pending_removed_scopes)
                    pending_removed_scopes.clear()
                    cascade_folders: list[str] = []
                    incomplete = False

                    if drive_perm_unavailable:
                        stale_scopes.add(_drive_scope_id(drive_id))
                        incomplete = True

                    # Register folders first so file ancestry is populated within the page.
                    for item in items:
                        if not _is_deleted_item(item):
                            ancestry.register_item(item)

                    for item in items:
                        item_id = item.get("id")
                        if not isinstance(item_id, str) or not item_id:
                            incomplete = True
                            continue

                        if _is_deleted_item(item):
                            deleted.add(_item_external_id(drive_id, item_id))
                            if _is_folder_item(item):
                                stale_scopes.add(_folder_scope_id(drive_id, item_id))
                            continue

                        if _is_folder_item(item):
                            if "root" in item or item_id == ancestry.root_id or item_id == "root":
                                stale_scopes.add(_drive_scope_id(drive_id))
                            else:
                                stale_scopes.add(_folder_scope_id(drive_id, item_id))
                            cascade_folders.append(item_id)
                            continue

                        if not _is_file_item(item):
                            # Live delta entry with neither file nor folder facet ⇒ unprovable.
                            incomplete = True
                            continue

                        ext_id = _item_external_id(drive_id, item_id)
                        if not _item_in_folder_scope(item, ancestry=ancestry, cfg=cfg):
                            # File moved out of selected folder scope ⇒ remove tombstone.
                            deleted.add(ext_id)
                            continue

                        try:
                            doc, _ = await cls._build_file_doc(
                                run.http,
                                item=item,
                                site=site,
                                site_id=site_id,
                                drive_id=drive_id,
                                ancestry=ancestry,
                                ctx=effective_ctx,
                                cap=cap,
                                raise_on_acl_error=True,
                            )
                        except _AclUnavailable:
                            stale_scopes.add(_drive_scope_id(drive_id))
                            incomplete = True
                            continue

                        if doc is not None:
                            emitted_external_ids.add(ext_id)
                            upserts.append(doc)

                    # On terminal page of this drive, run root-permission cascade if needed.
                    if next_link is None and drive_perm_changed:
                        stale_scopes.add(_drive_scope_id(drive_id))
                        cascade_folders.append(ancestry.root_id or prev_root_id)

                    # Execute budget-bounded descendant re-examination for changed containers.
                    for folder_id in dict.fromkeys(cascade_folders):
                        refetched, used, cascade_ok = await cls._refetch_folder_cascade(
                            run.http,
                            cfg=cfg,
                            site=site,
                            site_id=site_id,
                            drive_id=drive_id,
                            folder_id=folder_id,
                            ancestry=ancestry,
                            ctx=effective_ctx,
                            cap=cap,
                            already_emitted=emitted_external_ids,
                            budget=refetch_budget,
                        )
                        refetch_budget -= used
                        upserts.extend(refetched)
                        if not cascade_ok:
                            incomplete = True

                    next_delta = (
                        next_link if next_link is not None else (delta_link or prev_delta_link)
                    )
                    effective_root = ancestry.root_id or prev_root_id
                    stored_perm_hash = (
                        current_perm_hash
                        if (next_link is None and not incomplete and current_perm_hash is not None)
                        else prev_perm_hash
                    )
                    drive_states[d_key] = {
                        "delta_link": next_delta,
                        "root_id": effective_root,
                        "drive_perm_hash": stored_perm_hash,
                    }
                    yielded_any = True
                    yield SyncPage(
                        upserts=tuple(upserts),
                        deleted_external_ids=frozenset(deleted),
                        next_cursor=_encode_cursor(cfg, drive_states),
                        stale_scope_ids=frozenset(stale_scopes),
                        integrity=(
                            PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE
                        ),
                    )

                    if next_link is None:
                        break
                    current_delta_url = next_link
                else:
                    raise ConnectorError(
                        "sharepoint delta pagination exceeded safety limit",
                        code="sharepoint_api_error",
                    )

        if not yielded_any:
            yield SyncPage(
                upserts=(),
                deleted_external_ids=frozenset(),
                next_cursor=_encode_cursor(cfg, drive_states),
                stale_scope_ids=frozenset(pending_removed_scopes),
                integrity=PageIntegrity.COMPLETE,
            )

    # --- internal helpers ----------------------------------------------------

    @staticmethod
    def _effective_ctx(ctx: AclMappingContext | None) -> AclMappingContext:
        if ctx is not None:
            return ctx
        return AclMappingContext(
            email_to_user_id=MappingProxyType({}),
            evaluated_at=datetime.fromtimestamp(0, tz=UTC),
        )

    @staticmethod
    def _filter_drives(
        drives: list[dict[str, Any]], *, cfg: _SharePointConfig
    ) -> list[dict[str, Any]]:
        selected: list[dict[str, Any]] = []
        allow_ids = set(cfg.drive_ids) if cfg.drive_ids is not None else None
        for drv in drives:
            drive_type = drv.get("driveType", _DOCUMENT_LIBRARY_DRIVE_TYPE)
            if drive_type != _DOCUMENT_LIBRARY_DRIVE_TYPE:
                continue
            drv_id = drv.get("id")
            if not isinstance(drv_id, str) or not drv_id:
                continue
            if allow_ids is not None and drv_id not in allow_ids:
                continue
            selected.append(drv)
        return selected

    @classmethod
    async def _drain_initial_drive_delta(
        cls,
        http: httpx.AsyncClient,
        *,
        drive_id: str,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Drain initial ``/root/delta`` to collect all items + baseline deltaLink."""
        items: list[dict[str, Any]] = []
        next_url: str | None = None
        final_delta: str | None = None
        for _ in range(api._MAX_PAGINATION_PAGES):
            batch, next_link, delta_link = await api.list_drive_delta_page(
                http, drive_id=drive_id, delta_url=next_url
            )
            items.extend(batch)
            if delta_link is not None:
                final_delta = delta_link
            if next_link is None:
                return items, final_delta
            next_url = next_link
        raise ConnectorError(
            "sharepoint initial delta pagination exceeded safety limit",
            code="sharepoint_api_error",
        )

    @classmethod
    async def _fetch_authoritative_item_permissions(
        cls,
        http: httpx.AsyncClient,
        *,
        drive_id: str,
        item_id: str,
    ) -> list[dict[str, Any]]:
        """Fetch an item's effective permissions with bounded retry (fail closed)."""
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                return await api.list_drive_item_permissions(
                    http, drive_id=drive_id, item_id=item_id
                )
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "sharepoint.item_acl_fetch_failed",
                        drive_id=drive_id,
                        item_id=item_id,
                        code=exc.code,
                    )
                    raise _AclUnavailable(item_id) from exc
        raise _AclUnavailable(item_id)  # pragma: no cover — loop always returns/raises

    @classmethod
    async def _fetch_root_permission_hash(
        cls,
        http: httpx.AsyncClient,
        *,
        drive_id: str,
        root_id: str,
    ) -> str | None:
        """Fetch library root permission digest for library-level cascade detection."""
        try:
            perms = await api.list_drive_item_permissions(http, drive_id=drive_id, item_id=root_id)
        except ConnectorError:
            return None
        return _compute_permissions_hash(perms)

    @classmethod
    async def _build_file_doc(
        cls,
        http: httpx.AsyncClient,
        *,
        item: Mapping[str, Any],
        site: Mapping[str, Any],
        site_id: str,
        drive_id: str,
        ancestry: _DriveAncestry,
        ctx: AclMappingContext,
        cap: int,
        raise_on_acl_error: bool = False,
    ) -> tuple[FetchedDoc | None, bool]:
        """Fetch permissions + content for one file item → ``(doc | None, was_skipped)``."""
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            return None, True

        mime, kind = _resolve_file_mime_and_kind(item)
        if mime is None or kind is None:
            get_logger(__name__).info(
                "sharepoint.skip_unsupported_file",
                drive_id=drive_id,
                item_id=item_id,
            )
            return None, True

        raw_size = item.get("size")
        if isinstance(raw_size, int) and raw_size > cap:
            get_logger(__name__).info(
                "sharepoint.skip_oversize_file",
                drive_id=drive_id,
                item_id=item_id,
                size=raw_size,
            )
            return None, True

        try:
            permissions = await cls._fetch_authoritative_item_permissions(
                http, drive_id=drive_id, item_id=item_id
            )
        except _AclUnavailable:
            if raise_on_acl_error:
                raise
            return None, True

        principals = cls.map_acl(
            {
                "permissions": permissions,
                "has_unique_permissions": _item_has_unique_permissions(item),
            },
            ctx,
        )

        ancestors = ancestry.ancestor_folder_ids(item)
        scope_ids = frozenset(
            {
                _site_scope_id(site_id),
                _drive_scope_id(drive_id),
                *(_folder_scope_id(drive_id, anc) for anc in ancestors),
            }
        )

        payload = await api.download_drive_item(
            http, drive_id=drive_id, item_id=item_id, max_bytes=cap
        )
        if payload is None:
            get_logger(__name__).info(
                "sharepoint.skip_oversize_file",
                drive_id=drive_id,
                item_id=item_id,
            )
            return None, True

        raw_name = item.get("name")
        title = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else item_id
        url = _item_deep_link(item, site=site, drive_id=drive_id, item_id=item_id)
        modified_at = _parse_iso_utc(item.get("lastModifiedDateTime"))
        external_id = _item_external_id(drive_id, item_id)
        acl = SourceAcl(principals=principals, scope_ids=scope_ids)

        if kind == "binary":
            return (
                FetchedDoc(
                    title=title,
                    text="",
                    url=url,
                    external_id=external_id,
                    modified_at=modified_at,
                    acl=acl,
                    data=payload,
                    mime_type=mime,
                ),
                False,
            )

        decoded_text = payload.decode("utf-8", errors="replace")
        extracted = (
            _extract_html_text(decoded_text) if mime == "text/html" else _normalize_ws(decoded_text)
        )
        return (
            FetchedDoc(
                title=title,
                text=extracted,
                url=url,
                external_id=external_id,
                modified_at=modified_at,
                acl=acl,
                data=None,
                mime_type="text/plain",
            ),
            False,
        )

    @classmethod
    async def _refetch_folder_cascade(
        cls,
        http: httpx.AsyncClient,
        *,
        cfg: _SharePointConfig,
        site: Mapping[str, Any],
        site_id: str,
        drive_id: str,
        folder_id: str,
        ancestry: _DriveAncestry,
        ctx: AclMappingContext,
        cap: int,
        already_emitted: set[str],
        budget: int,
    ) -> tuple[list[FetchedDoc], int, bool]:
        """Re-examine descendants of a changed folder/library under ``budget``."""
        docs: list[FetchedDoc] = []
        used = 0
        queue: list[tuple[str, int]] = [(folder_id, 0)]
        visited_folders: set[str] = set()

        while queue:
            current_folder, depth = queue.pop(0)
            if current_folder in visited_folders:
                continue
            if depth >= _MAX_FOLDER_DEPTH:
                return docs, used, False
            visited_folders.add(current_folder)

            try:
                children = await api.list_drive_folder_children(
                    http, drive_id=drive_id, item_id=current_folder
                )
            except ConnectorError:
                return docs, used, False

            for child in children:
                if _is_deleted_item(child):
                    continue
                ancestry.register_item(child)
                child_id = child.get("id")
                if not isinstance(child_id, str) or not child_id:
                    continue
                if _is_folder_item(child):
                    queue.append((child_id, depth + 1))
                    continue
                if not _is_file_item(child):
                    continue
                if not _item_in_folder_scope(child, ancestry=ancestry, cfg=cfg):
                    continue
                ext_id = _item_external_id(drive_id, child_id)
                if ext_id in already_emitted:
                    continue
                if used >= budget:
                    return docs, used, False
                used += 1
                try:
                    doc, _ = await cls._build_file_doc(
                        http,
                        item=child,
                        site=site,
                        site_id=site_id,
                        drive_id=drive_id,
                        ancestry=ancestry,
                        ctx=ctx,
                        cap=cap,
                        raise_on_acl_error=True,
                    )
                except (_AclUnavailable, ConnectorError):
                    return docs, used, False
                if doc is not None:
                    already_emitted.add(ext_id)
                    docs.append(doc)

        return docs, used, True


__all__ = ("SharePointConnector",)
