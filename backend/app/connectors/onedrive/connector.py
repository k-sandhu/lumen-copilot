"""The Microsoft OneDrive connector — selective sync, ACL mirror & delta replay.

Issue #955, ADR-0019 §2/§3/§5. The single module boundary that talks to
Microsoft OneDrive / Microsoft Graph (ADR-0004): plain httpx against Microsoft
Graph v1.0 over the framework's guarded, authenticated ``run.http`` — no vendor
SDK, no vault/DB/config-secret access from connector code (ADR-0019 §4).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Microsoft Entra ID OAuth 2.0 endpoints + pinned host set
  (``login.microsoftonline.com``, ``graph.microsoft.com``) with strictly
  read-only scopes (``Files.Read.All``, ``User.Read``, ``offline_access``);
* ``fetch_account_email(http)`` — post-exchange identity probe
  (``GET /v1.0/me``);
* ``sync(source, run)`` — full read-only enumeration of the user's OneDrive or
  selected folders/files/paths, capturing the baseline ``/root/delta?token=latest``
  cursor **before** enumeration begins so changes during full import are never
  lost;
* ``fetch_changes(source, cursor, run)`` — incremental ``/root/delta`` replay
  yielding atomic :class:`SyncPage` batches, handling expired delta tokens
  (HTTP 410 / ``syncStateNotFound`` → :class:`CursorExpiredError`), tombstones
  and moves out of selected scope (→ ``deleted_external_ids``), container
  permission cascades (``stale_scope_ids`` + budget-bounded descendant
  re-examination), and fail-closed ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed ``driveItem/permissions`` mapper
  (:mod:`app.connectors.onedrive.acl`).

Also exposes domain-typed helpers :meth:`browse_tree` (paged OneDrive folder
tree browsing) and :meth:`preview_scope` (dry-run count of selected files and
skipped items without downloading bodies).
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from types import MappingProxyType
from typing import Any
from urllib.parse import quote, urlsplit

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
from app.connectors.onedrive import api
from app.connectors.onedrive.acl import map_acl as _map_acl_impl
from app.core.logging import get_logger
from app.domain.entities import Source

# Supported configuration modes.
_MODES = ("my_drive", "selected", "drive")

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "mode",
        "drive_id",
        "folder_ids",
        "file_ids",
        "folder_paths",
        "include_subfolders",
        "collection_id",
    }
)

# Validation patterns preventing path/header injection.
_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9!._-]{1,256}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

# Whitespace normalization for extracted HTML files.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Supported plain-text MIME types decoded directly to UTF-8 text.
_TEXT_MIMES = frozenset(
    {
        "text/plain",
        "text/markdown",
        "text/csv",
        "text/tab-separated-values",
        "application/json",
        "application/xml",
        "text/xml",
    }
)

# Supported plain-text file extensions (fallback when Graph omits/generalizes MIME).
_TEXT_EXTENSIONS = MappingProxyType(
    {
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".markdown": "text/markdown",
        ".csv": "text/plain",
        ".tsv": "text/plain",
        ".json": "text/plain",
        ".rst": "text/plain",
        ".log": "text/plain",
        ".yaml": "text/plain",
        ".yml": "text/plain",
        ".xml": "text/plain",
    }
)

# Supported HTML MIME types / extensions cleaned into readable plain text.
_HTML_MIMES = frozenset({"text/html", "application/xhtml+xml"})
_HTML_EXTENSIONS = frozenset({".html", ".htm"})

# Supported binary MIME types / extensions passed through to Lumen's ingestion parsers.
_PASSTHROUGH_MIMES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
)
_BINARY_EXTENSIONS = MappingProxyType(
    {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
)

# Tags excluded when stripping HTML files to plain text.
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_HEADING_LEVELS = MappingProxyType({"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6})
_BLOCK_TAGS = frozenset({"p", "div", "br", "section", "article", "blockquote", "pre"})

# Bounded ACL-fetch retries per item (ADR-0019 §2 fail closed).
_ACL_FETCH_ATTEMPTS = 2

# Cascade re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Upper bound on ancestor-chain walks and recursive folder depth (cycle guard).
_MAX_ANCESTOR_DEPTH = 64

# Selection bounds to prevent unbounded configuration payloads.
_MAX_FOLDER_SELECTIONS = 200
_MAX_FILE_SELECTIONS = 500

# Cursor schema version.
_CURSOR_VERSION = 1

# Internal sentinel representing the drive root during cascade re-examination.
_DRIVE_ROOT_SENTINEL = "__root__"


class _AclUnavailable(Exception):
    """An item's effective permissions could not be read this run (fail closed)."""


class _AncestryUnknown(Exception):
    """An item's ancestor chain could not be established this run (fail closed)."""


@dataclass(slots=True)
class _Ancestry:
    """Per-run call-local memo of ``item_id → parent_id`` for scope proofs.

    Keeps **"provably at drive root / no parent"** (``parents[id] is None``)
    distinct from **"could not read item"** (``id in unreadable``), so an
    unreadable ancestor never looks like a proven outside-scope container.
    """

    parents: dict[str, str | None] = field(default_factory=dict)
    unreadable: set[str] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class _OneDriveConfig:
    """Validated OneDrive source configuration."""

    mode: str
    drive_id: str | None
    folder_ids: tuple[str, ...]
    file_ids: tuple[str, ...]
    folder_paths: tuple[str, ...]
    include_subfolders: bool

    @property
    def is_selective(self) -> bool:
        """True when only explicitly selected folders/files/paths are in scope."""
        return bool(self.folder_ids or self.file_ids or self.folder_paths)


@dataclass(frozen=True, slots=True)
class _DecodedCursor:
    """Parsed incremental delta cursor state."""

    drive_id: str
    delta_link: str
    selected_folder_ids: tuple[str, ...]
    selected_file_ids: tuple[str, ...]


class _HtmlTextExtractor(HTMLParser):
    """Extract readable plain text from OneDrive HTML files."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if lower in _HEADING_LEVELS:
            prefix = "#" * _HEADING_LEVELS[lower]
            self._parts.append(f"\n\n{prefix} ")
            return
        if lower == "li":
            self._parts.append("\n- ")
            return
        if lower in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if lower in _HEADING_LEVELS:
            self._parts.append("\n\n")
            return
        if lower in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def _normalize_ws(text: str) -> str:
    collapsed = _WS_RUN.sub(" ", text)
    collapsed = _BLANK_LINES.sub("\n\n", collapsed)
    return "\n".join(line.strip() for line in collapsed.splitlines()).strip()


def _extract_html_text(html: str) -> str:
    if not html:
        return ""
    parser = _HtmlTextExtractor()
    parser.feed(html)
    parser.close()
    return _normalize_ws(parser.text())


def _validate_id(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value or not _ITEM_ID_RE.match(value):
        raise ConnectorConfigError(
            f"{field_name} must be a non-empty OneDrive identifier",
            code="invalid_config",
        )
    if value in {".", ".."}:
        raise ConnectorConfigError(
            f"{field_name} must not be a path traversal token",
            code="invalid_config",
        )
    return value


def _validate_id_list(raw: object, *, field_name: str, max_items: int) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConnectorConfigError(
            f"{field_name} must be a list of OneDrive identifiers",
            code="invalid_config",
        )
    if len(raw) > max_items:
        raise ConnectorConfigError(
            f"{field_name} may contain at most {max_items} identifiers",
            code="invalid_config",
        )
    seen: set[str] = set()
    cleaned: list[str] = []
    for entry in raw:
        item_id = _validate_id(entry, field_name=field_name)
        if item_id not in seen:
            seen.add(item_id)
            cleaned.append(item_id)
    return tuple(cleaned)


def _normalize_folder_path(raw: object) -> str:
    if not isinstance(raw, str):
        raise ConnectorConfigError(
            "folder_paths entries must be strings",
            code="invalid_config",
        )
    trimmed = raw.strip()
    if not trimmed or _CONTROL_CHAR_RE.search(trimmed):
        raise ConnectorConfigError(
            "folder_paths entries must be non-empty paths without control characters",
            code="invalid_config",
        )
    if not trimmed.startswith("/"):
        raise ConnectorConfigError(
            "folder_paths entries must start with '/'",
            code="invalid_config",
        )
    if "?" in trimmed or "#" in trimmed or "\\" in trimmed:
        raise ConnectorConfigError(
            "folder_paths entries must not contain '?', '#', or backslashes",
            code="invalid_config",
        )
    cleaned = trimmed.rstrip("/")
    if not cleaned:
        raise ConnectorConfigError(
            "folder_paths entries must name a folder path, not bare '/'",
            code="invalid_config",
        )
    segments = cleaned.split("/")[1:]
    if any(seg in {"", ".", ".."} for seg in segments):
        raise ConnectorConfigError(
            "folder_paths contains empty or traversal segments",
            code="invalid_config",
        )
    return cleaned


def _validate_folder_paths(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConnectorConfigError(
            "folder_paths must be a list of folder paths",
            code="invalid_config",
        )
    if len(raw) > _MAX_FOLDER_SELECTIONS:
        raise ConnectorConfigError(
            f"folder_paths may contain at most {_MAX_FOLDER_SELECTIONS} paths",
            code="invalid_config",
        )
    seen: set[str] = set()
    cleaned: list[str] = []
    for entry in raw:
        path = _normalize_folder_path(entry)
        key = path.casefold()
        if key not in seen:
            seen.add(key)
            cleaned.append(path)
    return tuple(cleaned)


def _parse_config(config: Mapping[str, object]) -> _OneDriveConfig:
    """Validate and parse OneDrive source config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(
            f"unknown onedrive config keys: {', '.join(unknown)}",
            code="invalid_config",
        )

    mode = config.get("mode")
    if not isinstance(mode, str) or mode not in _MODES:
        raise ConnectorConfigError(
            f"onedrive mode must be one of {_MODES}",
            code="invalid_config",
        )

    raw_drive_id = config.get("drive_id")
    drive_id: str | None = None
    if raw_drive_id is not None:
        drive_id = _validate_id(raw_drive_id, field_name="drive_id")

    folder_ids = _validate_id_list(
        config.get("folder_ids"),
        field_name="folder_ids",
        max_items=_MAX_FOLDER_SELECTIONS,
    )
    file_ids = _validate_id_list(
        config.get("file_ids"),
        field_name="file_ids",
        max_items=_MAX_FILE_SELECTIONS,
    )
    folder_paths = _validate_folder_paths(config.get("folder_paths"))

    include_subfolders = config.get("include_subfolders", True)
    if not isinstance(include_subfolders, bool):
        raise ConnectorConfigError(
            "include_subfolders must be a boolean",
            code="invalid_config",
        )

    if mode == "my_drive":
        if drive_id is not None or folder_ids or file_ids or folder_paths:
            raise ConnectorConfigError(
                "my_drive mode takes no drive_id, folder_ids, file_ids, or folder_paths",
                code="invalid_config",
            )
    elif mode == "selected":
        if not (folder_ids or file_ids or folder_paths):
            raise ConnectorConfigError(
                "selected mode requires at least one of folder_ids, file_ids, or folder_paths",
                code="invalid_config",
            )
    else:  # drive
        if drive_id is None:
            raise ConnectorConfigError(
                "drive mode requires drive_id",
                code="invalid_config",
            )

    return _OneDriveConfig(
        mode=mode,
        drive_id=drive_id,
        folder_ids=folder_ids,
        file_ids=file_ids,
        folder_paths=folder_paths,
        include_subfolders=include_subfolders,
    )


def _drive_scope_id(drive_id: str) -> str:
    return f"drive:{drive_id}"


def _folder_scope_id(drive_id: str, folder_id: str) -> str:
    return f"folder:{drive_id}:{folder_id}"


def _item_external_id(drive_id: str, item_id: str) -> str:
    return f"onedrive:{drive_id}:{item_id}"


def _encode_cursor(
    *,
    drive_id: str,
    delta_link: str,
    selected_folder_ids: tuple[str, ...] = (),
    selected_file_ids: tuple[str, ...] = (),
) -> str:
    return json.dumps(
        {
            "v": _CURSOR_VERSION,
            "drive_id": drive_id,
            "delta_link": delta_link,
            "selected_folder_ids": sorted(set(selected_folder_ids)),
            "selected_file_ids": sorted(set(selected_file_ids)),
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(cursor: str, cfg: _OneDriveConfig) -> _DecodedCursor:
    """Parse and validate a stored cursor; raises CursorExpiredError on drift/corruption."""
    if not isinstance(cursor, str) or not cursor.strip():
        raise CursorExpiredError("onedrive cursor is empty")
    try:
        payload = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("onedrive cursor is not valid JSON") from exc
    if not isinstance(payload, dict) or payload.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("onedrive cursor version mismatch")

    drive_id = payload.get("drive_id")
    if not isinstance(drive_id, str) or not _ITEM_ID_RE.match(drive_id):
        raise CursorExpiredError("onedrive cursor carries an invalid drive_id")
    if cfg.drive_id is not None and cfg.drive_id != drive_id:
        raise CursorExpiredError("onedrive cursor drive_id no longer matches configured drive")

    delta_link = payload.get("delta_link")
    if not isinstance(delta_link, str) or not delta_link:
        raise CursorExpiredError("onedrive cursor carries no delta_link")
    api.validate_graph_url(delta_link, as_cursor=True)

    raw_folders = payload.get("selected_folder_ids")
    raw_files = payload.get("selected_file_ids")
    if not isinstance(raw_folders, list) or not isinstance(raw_files, list):
        raise CursorExpiredError("onedrive cursor selection state is malformed")

    folder_ids: list[str] = []
    for entry in raw_folders:
        if not isinstance(entry, str) or not _ITEM_ID_RE.match(entry):
            raise CursorExpiredError("onedrive cursor carries an invalid selected folder id")
        folder_ids.append(entry)

    file_ids: list[str] = []
    for entry in raw_files:
        if not isinstance(entry, str) or not _ITEM_ID_RE.match(entry):
            raise CursorExpiredError("onedrive cursor carries an invalid selected file id")
        file_ids.append(entry)

    # If the user changed explicit folder_ids/file_ids since the cursor was minted,
    # force a clean full resync so newly selected items are imported and deselected
    # items are reconciled away.
    if cfg.is_selective:
        if not set(cfg.folder_ids).issubset(set(folder_ids)):
            raise CursorExpiredError("onedrive selected folder_ids changed since cursor capture")
        if set(cfg.file_ids) != set(file_ids):
            raise CursorExpiredError("onedrive selected file_ids changed since cursor capture")
        if not cfg.folder_paths and set(cfg.folder_ids) != set(folder_ids):
            raise CursorExpiredError("onedrive selected folder_ids narrowed since cursor capture")
    elif folder_ids or file_ids:
        raise CursorExpiredError("onedrive scope broadened since cursor capture")

    return _DecodedCursor(
        drive_id=drive_id,
        delta_link=delta_link,
        selected_folder_ids=tuple(sorted(set(folder_ids))),
        selected_file_ids=tuple(sorted(set(file_ids))),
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


def _item_web_url(item: Mapping[str, Any], *, drive_id: str, item_id: str) -> str:
    web_url = item.get("webUrl")
    if _is_valid_https_url(web_url):
        assert isinstance(web_url, str)
        return web_url.strip()
    return (
        f"https://onedrive.live.com/?cid={quote(drive_id, safe='')}"
        f"&id={quote(item_id, safe='')}"
    )


def _is_deleted_item(item: Mapping[str, Any]) -> bool:
    return "@removed" in item or "deleted" in item


def _is_root_item(item: Mapping[str, Any]) -> bool:
    return isinstance(item.get("root"), Mapping)


def _is_folder_item(item: Mapping[str, Any]) -> bool:
    return isinstance(item.get("folder"), Mapping)


def _is_file_item(item: Mapping[str, Any]) -> bool:
    return isinstance(item.get("file"), Mapping) and "package" not in item


def _parent_id_of(item: Mapping[str, Any]) -> str | None:
    parent_ref = item.get("parentReference")
    if not isinstance(parent_ref, Mapping):
        return None
    parent_id = parent_ref.get("id")
    if isinstance(parent_id, str) and parent_id:
        return parent_id
    return None


def _parent_is_drive_root(item: Mapping[str, Any]) -> bool:
    parent_ref = item.get("parentReference")
    if not isinstance(parent_ref, Mapping):
        return False
    path = parent_ref.get("path")
    return isinstance(path, str) and path.rstrip("/").endswith("/root:")


def _item_display_path(item: Mapping[str, Any]) -> str:
    name = item.get("name")
    safe_name = name if isinstance(name, str) and name else str(item.get("id", ""))
    parent_ref = item.get("parentReference")
    if isinstance(parent_ref, Mapping):
        raw_path = parent_ref.get("path")
        if isinstance(raw_path, str) and "/root:" in raw_path:
            prefix = raw_path.split("/root:", 1)[1].rstrip("/")
            return f"{prefix}/{safe_name}" if prefix else f"/{safe_name}"
    return f"/{safe_name}"


def _classify_file_content(item: Mapping[str, Any]) -> tuple[str, str] | None:
    """Classify a file item as ``("text" | "html" | "binary", mime_type)``, or ``None``.

    Returns ``None`` for unsupported file formats so they are cleanly skipped
    (and counted in ``skipped_count``) rather than downloaded.
    """
    file_facet = item.get("file")
    raw_mime = file_facet.get("mimeType") if isinstance(file_facet, Mapping) else None
    mime = raw_mime.split(";", 1)[0].strip().casefold() if isinstance(raw_mime, str) else ""

    if mime in _HTML_MIMES:
        return "html", "text/plain"
    if mime in _TEXT_MIMES:
        return "text", "text/markdown" if mime == "text/markdown" else "text/plain"
    if mime in _PASSTHROUGH_MIMES:
        return "binary", mime

    name = item.get("name")
    ext = posixpath.splitext(name.casefold())[1] if isinstance(name, str) else ""
    if ext in _HTML_EXTENSIONS:
        return "html", "text/plain"
    if ext in _TEXT_EXTENSIONS:
        return "text", _TEXT_EXTENSIONS[ext]
    if ext in _BINARY_EXTENSIONS:
        return "binary", _BINARY_EXTENSIONS[ext]
    return None


def _declared_size(item: Mapping[str, Any]) -> int | None:
    raw = item.get("size")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return None


@dataclass(frozen=True, eq=False, repr=False)
class OneDriveConnector:
    """The managed Microsoft OneDrive connector (Issue #955, ADR-0019)."""

    name = "onedrive"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise OneDrive source configuration (INV-8)."""
        parsed = _parse_config(config)
        normalized: dict[str, object] = {"mode": parsed.mode}
        if parsed.drive_id is not None:
            normalized["drive_id"] = parsed.drive_id
        if parsed.folder_ids:
            normalized["folder_ids"] = list(parsed.folder_ids)
        if parsed.file_ids:
            normalized["file_ids"] = list(parsed.file_ids)
        if parsed.folder_paths:
            normalized["folder_paths"] = list(parsed.folder_paths)
        if parsed.mode != "my_drive":
            normalized["include_subfolders"] = parsed.include_subfolders
        return normalized

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Microsoft Entra ID OAuth 2.0 endpoints + pinned host set (ADR-0019 §4/§5).

        Strictly read-only Graph scopes (``Files.Read.All``, ``User.Read``,
        ``offline_access``). Reuses Lumen's single shared OAuth engine.
        """
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
            token_url="https://login.microsoftonline.com/common/oauth2/v2.0/token",
            scopes=(
                "Files.Read.All",
                "User.Read",
                "offline_access",
            ),
            client_id=get_settings().onedrive_oauth_client_id,
            client_secret=get_settings().onedrive_oauth_client_secret,
            allowed_hosts=("login.microsoftonline.com", "graph.microsoft.com"),
            extra_authorize_params={
                "prompt": "consent",
                "response_mode": "query",
            },
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange Entra ID identity probe (``GET /v1.0/me``)."""
        try:
            return await api.fetch_me_email(http)
        except ConnectorError:
            return None

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed OneDrive driveItem effective-permission mapper."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token + drive reachability probe; reports faults, never raises."""
        try:
            cfg = _parse_config(source.config)
            email = await api.fetch_me_email(run.http)
            if cfg.drive_id is not None:
                drive = await api.get_drive(run.http, drive_id=cfg.drive_id)
            else:
                drive = await api.get_my_drive(run.http)
            drive_id = drive.get("id")
            if not isinstance(drive_id, str) or not drive_id:
                return ConnectorHealth(healthy=False, detail="onedrive returned no drive id")
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email or drive_id)

    # --- interactive helpers: paged tree browse + scope preview --------------

    @classmethod
    async def browse_tree(
        cls,
        source: Source,
        run: ConnectorRun,
        *,
        folder_id: str | None = None,
        next_link: str | None = None,
        page_size: int = 50,
    ) -> dict[str, object]:
        """Browse one page of a OneDrive folder tree for interactive scope selection."""
        cfg = _parse_config(source.config)
        drive_id = await cls._resolve_drive_id(run.http, cfg)
        if folder_id is not None:
            folder_id = _validate_id(folder_id, field_name="folder_id")
        bounded_size = max(1, min(page_size, 200))
        items, out_next = await api.list_children_page(
            run.http,
            drive_id=drive_id,
            item_id=folder_id,
            next_link=next_link,
            top=bounded_size,
        )
        entries: list[dict[str, object]] = []
        for item in items:
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id or _is_deleted_item(item):
                continue
            name = item.get("name")
            title = name if isinstance(name, str) and name else item_id
            if _is_folder_item(item):
                folder_facet = item.get("folder")
                child_count = (
                    folder_facet.get("childCount")
                    if isinstance(folder_facet, Mapping)
                    and isinstance(folder_facet.get("childCount"), int)
                    else 0
                )
                entries.append(
                    {
                        "id": item_id,
                        "name": title,
                        "kind": "folder",
                        "path": _item_display_path(item),
                        "child_count": child_count,
                    }
                )
            elif _is_file_item(item):
                classified = _classify_file_content(item)
                entries.append(
                    {
                        "id": item_id,
                        "name": title,
                        "kind": "file",
                        "path": _item_display_path(item),
                        "size": _declared_size(item),
                        "mime_type": classified[1] if classified is not None else None,
                        "supported": classified is not None,
                    }
                )
        return {
            "drive_id": drive_id,
            "folder_id": folder_id,
            "items": entries,
            "next_link": out_next,
        }

    @classmethod
    async def preview_scope(cls, source: Source, run: ConnectorRun) -> dict[str, object]:
        """Dry-run scope preview: count ingestible vs skipped files without downloading."""
        from app.core.config import get_settings

        cap = get_settings().onedrive_fetch_max_bytes
        cfg = _parse_config(source.config)
        drive_id = await cls._resolve_drive_id(run.http, cfg)
        resolved_folders, missing_paths = await cls._resolve_selected_folders(
            run.http, drive_id=drive_id, cfg=cfg
        )
        files, _, skipped_enumeration = await cls._enumerate_selected(
            run.http,
            drive_id=drive_id,
            cfg=cfg,
            selected_folder_ids=resolved_folders,
        )
        ingestible = 0
        unsupported = 0
        oversize = 0
        for item in files:
            classified = _classify_file_content(item)
            if classified is None:
                unsupported += 1
                continue
            size = _declared_size(item)
            if size is not None and size > cap:
                oversize += 1
                continue
            ingestible += 1
        return {
            "drive_id": drive_id,
            "mode": cfg.mode,
            "selected_folder_ids": list(resolved_folders),
            "selected_file_ids": list(cfg.file_ids),
            "missing_folder_paths": list(missing_paths),
            "estimated_file_count": ingestible,
            "unsupported_count": unsupported,
            "oversize_count": oversize,
            "skipped_count": unsupported + oversize + skipped_enumeration + len(missing_paths),
        }

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of configured OneDrive scope (ADR-0019 §3).

        Captures the baseline ``/root/delta?token=latest`` cursor **before**
        enumeration begins so the first incremental replay covers the full
        enumeration window without losing concurrent edits or revocations.
        """
        from app.core.config import get_settings

        cap = get_settings().onedrive_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = run.acl_context

        drive_id = await cls._resolve_drive_id(run.http, cfg)
        baseline_delta_link = await cls._capture_baseline_delta_link(run.http, drive_id=drive_id)

        resolved_folders, missing_paths = await cls._resolve_selected_folders(
            run.http, drive_id=drive_id, cfg=cfg
        )
        files, chains, skipped_enum = await cls._enumerate_selected(
            run.http,
            drive_id=drive_id,
            cfg=cfg,
            selected_folder_ids=resolved_folders,
        )

        docs: list[FetchedDoc] = []
        skipped = skipped_enum + len(missing_paths)

        for item in files:
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id:
                skipped += 1
                continue
            try:
                doc = await cls._fetch_doc(
                    run.http,
                    drive_id=drive_id,
                    item=item,
                    scope_chain=chains.get(item_id, (_drive_scope_id(drive_id),)),
                    ctx=ctx,
                    cap=cap,
                )
            except _AclUnavailable:
                skipped += 1
                continue
            if doc is None:
                skipped += 1
                continue
            docs.append(doc)

        baseline_cursor = _encode_cursor(
            drive_id=drive_id,
            delta_link=baseline_delta_link,
            selected_folder_ids=resolved_folders if cfg.is_selective else (),
            selected_file_ids=cfg.file_ids if cfg.is_selective else (),
        )
        return FullSyncResult(
            docs=tuple(docs),
            baseline_cursor=baseline_cursor,
            skipped_count=skipped,
        )

    # --- incremental delta replay -------------------------------------------

    @classmethod
    async def fetch_changes(
        cls, source: Source, cursor: str, run: ConnectorRun
    ) -> AsyncIterator[SyncPage]:
        """Replay OneDrive ``/root/delta`` from ``cursor`` as §3 :class:`SyncPage`\\ s.

        Per page:

        * ``@removed`` / ``deleted`` items → ``deleted_external_ids``;
        * changes to containers in/above scope → ``stale_scope_ids`` plus
          budget-bounded in-run descendant re-examination;
        * files moved **out** of selected scope or no longer ingestible →
          ``deleted_external_ids`` (reconciles away stale rows);
        * unprovable ancestry, missing item facets, enumeration failure,
          budget exhaustion, or unreadable ACL → ``PageIntegrity.INCOMPLETE``
          (framework fails closed source-wide);
        * HTTP 410 / ``syncStateNotFound`` or invalid cursor →
          :class:`CursorExpiredError` before any page is yielded.
        """
        from app.core.config import get_settings

        cap = get_settings().onedrive_fetch_max_bytes
        cfg = _parse_config(source.config)
        decoded = _decode_cursor(cursor, cfg)
        drive_id = decoded.drive_id
        selected_folders = frozenset(decoded.selected_folder_ids)
        selected_files = frozenset(decoded.selected_file_ids)
        ctx = run.acl_context

        current_url = decoded.delta_link
        refetch_budget = _CASCADE_REFETCH_BUDGET
        memo = _Ancestry()

        while True:
            items, next_link, delta_link = await api.list_drive_delta_page(
                run.http, drive_id=drive_id, delta_url=current_url
            )
            upserts_by_id: dict[str, FetchedDoc] = {}
            deleted: set[str] = set()
            stale_scopes: set[str] = set()
            refetch_roots: set[str] = set()
            refetch_files: set[str] = set()
            incomplete = False

            for item in items:
                item_id = item.get("id")
                if not isinstance(item_id, str) or not item_id:
                    incomplete = True
                    continue

                cls._record_parent_in_memo(item, memo)

                if _is_deleted_item(item):
                    deleted.add(_item_external_id(drive_id, item_id))
                    if _is_folder_item(item):
                        stale_scopes.add(_folder_scope_id(drive_id, item_id))
                    continue

                if _is_root_item(item):
                    stale_scopes.add(_drive_scope_id(drive_id))
                    if cfg.is_selective:
                        refetch_roots.update(selected_folders)
                        refetch_files.update(selected_files)
                    else:
                        refetch_roots.add(_DRIVE_ROOT_SENTINEL)
                    continue

                if _is_folder_item(item):
                    try:
                        relation = await cls._container_relation(
                            run.http,
                            drive_id=drive_id,
                            folder_id=item_id,
                            item=item,
                            cfg=cfg,
                            selected_folders=selected_folders,
                            selected_files=selected_files,
                            memo=memo,
                        )
                    except _AncestryUnknown:
                        get_logger(__name__).warning(
                            "onedrive.container_scope_unprovable",
                            drive_id=drive_id,
                            folder_id=item_id,
                        )
                        incomplete = True
                        continue
                    if relation == "outside":
                        continue
                    stale_scopes.add(_folder_scope_id(drive_id, item_id))
                    if relation == "inside":
                        refetch_roots.add(item_id)
                    else:  # "above" — re-examine only configured selections, never siblings
                        refetch_roots.update(selected_folders)
                        refetch_files.update(selected_files)
                    continue

                if _is_file_item(item):
                    try:
                        in_scope = await cls._is_file_in_scope(
                            run.http,
                            drive_id=drive_id,
                            item=item,
                            cfg=cfg,
                            selected_folders=selected_folders,
                            selected_files=selected_files,
                            memo=memo,
                        )
                    except _AncestryUnknown:
                        get_logger(__name__).warning(
                            "onedrive.file_scope_unprovable",
                            drive_id=drive_id,
                            item_id=item_id,
                        )
                        incomplete = True
                        continue
                    if not in_scope:
                        # Outside selected scope now: never import, and reconcile away
                        # any previously synced row moved out of scope.
                        deleted.add(_item_external_id(drive_id, item_id))
                        continue
                    chain = await cls._build_scope_chain(
                        run.http, drive_id=drive_id, item=item, memo=memo
                    )
                    try:
                        doc = await cls._fetch_doc(
                            run.http,
                            drive_id=drive_id,
                            item=item,
                            scope_chain=chain,
                            ctx=ctx,
                            cap=cap,
                        )
                    except _AclUnavailable:
                        incomplete = True
                        continue
                    if doc is None:
                        deleted.add(_item_external_id(drive_id, item_id))
                        continue
                    assert doc.external_id is not None
                    upserts_by_id[doc.external_id] = doc
                    continue

                # Non-deleted delta entry lacking file/folder/root facet: unprovable.
                incomplete = True

            # Cascade re-examination of changed containers (budget-bounded).
            for root_id in sorted(refetch_roots):
                recursive = (
                    True
                    if (not cfg.is_selective or root_id == _DRIVE_ROOT_SENTINEL)
                    else cfg.include_subfolders
                )
                refetched, used, complete = await cls._refetch_folder_scope(
                    run.http,
                    drive_id=drive_id,
                    root_id=None if root_id == _DRIVE_ROOT_SENTINEL else root_id,
                    recursive=recursive,
                    ctx=ctx,
                    cap=cap,
                    budget=refetch_budget,
                    memo=memo,
                )
                refetch_budget -= used
                for doc in refetched:
                    if doc.external_id is not None:
                        upserts_by_id[doc.external_id] = doc
                if not complete:
                    incomplete = True

            for file_id in sorted(refetch_files):
                if refetch_budget <= 0:
                    incomplete = True
                    break
                refetch_budget -= 1
                try:
                    fetched_item = await api.get_item(run.http, drive_id=drive_id, item_id=file_id)
                except ConnectorError as exc:
                    if exc.code == "onedrive_auth_error":
                        raise
                    incomplete = True
                    continue
                if fetched_item is None or _is_deleted_item(fetched_item):
                    deleted.add(_item_external_id(drive_id, file_id))
                    continue
                if not _is_file_item(fetched_item):
                    continue
                chain = await cls._build_scope_chain(
                    run.http, drive_id=drive_id, item=fetched_item, memo=memo
                )
                try:
                    doc = await cls._fetch_doc(
                        run.http,
                        drive_id=drive_id,
                        item=fetched_item,
                        scope_chain=chain,
                        ctx=ctx,
                        cap=cap,
                    )
                except _AclUnavailable:
                    incomplete = True
                    continue
                if doc is None:
                    deleted.add(_item_external_id(drive_id, file_id))
                    continue
                assert doc.external_id is not None
                upserts_by_id[doc.external_id] = doc

            terminal = next_link is None
            if terminal:
                if not delta_link:
                    raise ConnectorError(
                        "onedrive delta returned neither @odata.nextLink nor @odata.deltaLink",
                        code="onedrive_api_error",
                    )
                next_url = delta_link
            else:
                assert next_link is not None
                next_url = next_link

            next_cursor = _encode_cursor(
                drive_id=drive_id,
                delta_link=next_url,
                selected_folder_ids=decoded.selected_folder_ids,
                selected_file_ids=decoded.selected_file_ids,
            )

            # Never simultaneously delete and upsert the same external_id.
            deleted -= set(upserts_by_id.keys())

            yield SyncPage(
                upserts=tuple(upserts_by_id.values()),
                deleted_external_ids=frozenset(deleted),
                next_cursor=next_cursor,
                stale_scope_ids=frozenset(stale_scopes),
                integrity=PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE,
            )
            if terminal:
                return
            current_url = next_url

    # --- internal helpers ----------------------------------------------------

    @classmethod
    async def _resolve_drive_id(cls, http: httpx.AsyncClient, cfg: _OneDriveConfig) -> str:
        if cfg.drive_id is not None:
            drive = await api.get_drive(http, drive_id=cfg.drive_id)
            drive_id = drive.get("id")
            return drive_id if isinstance(drive_id, str) and drive_id else cfg.drive_id
        drive = await api.get_my_drive(http)
        drive_id = drive.get("id")
        if not isinstance(drive_id, str) or not drive_id:
            raise ConnectorError(
                "onedrive /me/drive returned no drive id",
                code="onedrive_api_error",
            )
        return drive_id

    @classmethod
    async def _capture_baseline_delta_link(cls, http: httpx.AsyncClient, *, drive_id: str) -> str:
        """Capture the baseline deltaLink BEFORE full enumeration starts (ADR-0019 §3)."""
        _, next_link, delta_link = await api.list_drive_delta_page(
            http, drive_id=drive_id, token_latest=True
        )
        guard = 0
        while delta_link is None and next_link is not None and guard < 10:
            guard += 1
            _, next_link, delta_link = await api.list_drive_delta_page(
                http, drive_id=drive_id, delta_url=next_link
            )
        if not delta_link:
            raise ConnectorError(
                "onedrive delta baseline returned no @odata.deltaLink",
                code="onedrive_api_error",
            )
        return delta_link

    @classmethod
    async def _resolve_selected_folders(
        cls,
        http: httpx.AsyncClient,
        *,
        drive_id: str,
        cfg: _OneDriveConfig,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Combine explicit ``folder_ids`` with resolved ``folder_paths``."""
        seen: set[str] = set()
        resolved: list[str] = []
        missing_paths: list[str] = []

        for fid in cfg.folder_ids:
            if fid not in seen:
                seen.add(fid)
                resolved.append(fid)

        for folder_path in cfg.folder_paths:
            item = await api.get_item_by_path(http, drive_id=drive_id, folder_path=folder_path)
            if item is None or not _is_folder_item(item):
                missing_paths.append(folder_path)
                continue
            item_id = item.get("id")
            if isinstance(item_id, str) and item_id and item_id not in seen:
                seen.add(item_id)
                resolved.append(item_id)

        return tuple(resolved), tuple(missing_paths)

    @classmethod
    async def _enumerate_selected(
        cls,
        http: httpx.AsyncClient,
        *,
        drive_id: str,
        cfg: _OneDriveConfig,
        selected_folder_ids: tuple[str, ...],
    ) -> tuple[list[dict[str, Any]], dict[str, tuple[str, ...]], int]:
        """Enumerate all in-scope files and their container scope chains."""
        files_by_id: dict[str, dict[str, Any]] = {}
        chains: dict[str, tuple[str, ...]] = {}
        skipped = 0
        memo = _Ancestry()

        if not cfg.is_selective:
            found, found_chains = await cls._walk_folder_tree(
                http,
                drive_id=drive_id,
                folder_id=None,
                recursive=True,
                base_chain=(_drive_scope_id(drive_id),),
            )
            for item in found:
                item_id = item.get("id")
                if isinstance(item_id, str) and item_id:
                    files_by_id[item_id] = item
                    chains[item_id] = found_chains.get(item_id, (_drive_scope_id(drive_id),))
            return list(files_by_id.values()), chains, skipped

        for folder_id in selected_folder_ids:
            folder_item = await api.get_item(http, drive_id=drive_id, item_id=folder_id)
            if (
                folder_item is None
                or _is_deleted_item(folder_item)
                or not _is_folder_item(folder_item)
            ):
                skipped += 1
                continue
            cls._record_parent_in_memo(folder_item, memo)
            folder_ancestors = await cls._build_scope_chain(
                http, drive_id=drive_id, item=folder_item, memo=memo
            )
            base_chain = tuple(
                dict.fromkeys((*folder_ancestors, _folder_scope_id(drive_id, folder_id)))
            )
            found, found_chains = await cls._walk_folder_tree(
                http,
                drive_id=drive_id,
                folder_id=folder_id,
                recursive=cfg.include_subfolders,
                base_chain=base_chain,
            )
            for item in found:
                item_id = item.get("id")
                if isinstance(item_id, str) and item_id:
                    files_by_id[item_id] = item
                    chains[item_id] = found_chains.get(item_id, base_chain)

        for file_id in cfg.file_ids:
            if file_id in files_by_id:
                continue
            fetched_file = await api.get_item(http, drive_id=drive_id, item_id=file_id)
            if (
                fetched_file is None
                or _is_deleted_item(fetched_file)
                or not _is_file_item(fetched_file)
            ):
                skipped += 1
                continue
            cls._record_parent_in_memo(fetched_file, memo)
            files_by_id[file_id] = fetched_file
            chains[file_id] = await cls._build_scope_chain(
                http, drive_id=drive_id, item=fetched_file, memo=memo
            )

        return list(files_by_id.values()), chains, skipped

    @classmethod
    async def _walk_folder_tree(
        cls,
        http: httpx.AsyncClient,
        *,
        drive_id: str,
        folder_id: str | None,
        recursive: bool,
        base_chain: tuple[str, ...],
    ) -> tuple[list[dict[str, Any]], dict[str, tuple[str, ...]]]:
        """BFS walk of a OneDrive folder subtree, tracking ancestor scope chains."""
        files: list[dict[str, Any]] = []
        chains: dict[str, tuple[str, ...]] = {}
        visited_folders: set[str] = set()
        if folder_id is not None:
            visited_folders.add(folder_id)

        queue: list[tuple[str | None, tuple[str, ...], int]] = [(folder_id, base_chain, 0)]
        while queue:
            current_id, current_chain, depth = queue.pop(0)
            children = await api.list_children(http, drive_id=drive_id, item_id=current_id)
            for child in children:
                child_id = child.get("id")
                if not isinstance(child_id, str) or not child_id or _is_deleted_item(child):
                    continue
                if _is_folder_item(child):
                    if (
                        recursive
                        and depth < _MAX_ANCESTOR_DEPTH
                        and child_id not in visited_folders
                    ):
                        visited_folders.add(child_id)
                        next_chain = (*current_chain, _folder_scope_id(drive_id, child_id))
                        queue.append((child_id, next_chain, depth + 1))
                elif _is_file_item(child):
                    files.append(child)
                    chains[child_id] = current_chain
        return files, chains

    @staticmethod
    def _record_parent_in_memo(item: Mapping[str, Any], memo: _Ancestry) -> None:
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            return
        if _is_root_item(item):
            memo.parents[item_id] = None
            return
        parent_id = _parent_id_of(item)
        if parent_id is not None:
            memo.parents[item_id] = None if _parent_is_drive_root(item) else parent_id

    @classmethod
    async def _parent_of(
        cls,
        http: httpx.AsyncClient,
        *,
        drive_id: str,
        item_id: str,
        memo: _Ancestry,
        strict: bool,
    ) -> str | None:
        if item_id in memo.parents:
            return memo.parents[item_id]
        if item_id in memo.unreadable:
            if strict:
                raise _AncestryUnknown(item_id)
            return None
        try:
            item = await api.get_item(http, drive_id=drive_id, item_id=item_id)
        except ConnectorError as exc:
            if exc.code == "onedrive_auth_error":
                raise
            memo.unreadable.add(item_id)
            if strict:
                raise _AncestryUnknown(item_id) from exc
            return None
        if item is None:
            memo.parents[item_id] = None
            return None
        if _is_root_item(item) or _parent_is_drive_root(item):
            memo.parents[item_id] = None
            return None
        parent_id = _parent_id_of(item)
        memo.parents[item_id] = parent_id
        return parent_id

    @classmethod
    async def _walk_up(
        cls,
        http: httpx.AsyncClient,
        *,
        drive_id: str,
        start_id: str,
        memo: _Ancestry,
        strict: bool,
        stop_at: frozenset[str] | None = None,
    ) -> tuple[str, ...]:
        """Walk upward from ``start_id`` (exclusive) returning ancestor folder IDs."""
        chain: list[str] = []
        seen: set[str] = {start_id}
        current = start_id
        for _ in range(_MAX_ANCESTOR_DEPTH):
            parent = await cls._parent_of(
                http, drive_id=drive_id, item_id=current, memo=memo, strict=strict
            )
            if parent is None or parent in seen:
                break
            seen.add(parent)
            chain.append(parent)
            if stop_at is not None and parent in stop_at:
                break
            current = parent
        return tuple(chain)

    @classmethod
    async def _is_file_in_scope(
        cls,
        http: httpx.AsyncClient,
        *,
        drive_id: str,
        item: Mapping[str, Any],
        cfg: _OneDriveConfig,
        selected_folders: frozenset[str],
        selected_files: frozenset[str],
        memo: _Ancestry,
    ) -> bool:
        """Prove whether a changed file sits inside the configured OneDrive scope."""
        if not cfg.is_selective:
            return True
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id in selected_files:
            return True
        if not selected_folders:
            return False
        if _parent_is_drive_root(item):
            return False
        parent_id = _parent_id_of(item)
        if parent_id is None:
            return False
        if parent_id in selected_folders:
            return True
        if not cfg.include_subfolders:
            return False
        ancestors = await cls._walk_up(
            http,
            drive_id=drive_id,
            start_id=parent_id,
            memo=memo,
            strict=True,
            stop_at=selected_folders,
        )
        return any(ancestor in selected_folders for ancestor in ancestors)

    @classmethod
    async def _container_relation(
        cls,
        http: httpx.AsyncClient,
        *,
        drive_id: str,
        folder_id: str,
        item: Mapping[str, Any],
        cfg: _OneDriveConfig,
        selected_folders: frozenset[str],
        selected_files: frozenset[str],
        memo: _Ancestry,
    ) -> str:
        """Classify a changed folder as ``"inside"``, ``"above"``, or ``"outside"``."""
        if not cfg.is_selective:
            return "inside"
        if folder_id in selected_folders:
            return "inside"

        inside_unprovable = False
        if cfg.include_subfolders and selected_folders:
            parent_id = None if _parent_is_drive_root(item) else _parent_id_of(item)
            if parent_id in selected_folders:
                return "inside"
            if parent_id is not None:
                try:
                    ancestors = await cls._walk_up(
                        http,
                        drive_id=drive_id,
                        start_id=parent_id,
                        memo=memo,
                        strict=True,
                        stop_at=selected_folders,
                    )
                    if any(a in selected_folders for a in ancestors):
                        return "inside"
                except _AncestryUnknown:
                    inside_unprovable = True

        # Check whether this folder is an ancestor ABOVE any selected folder or file.
        stop_target = frozenset({folder_id})
        for target_id in sorted(selected_folders | selected_files):
            ancestors = await cls._walk_up(
                http,
                drive_id=drive_id,
                start_id=target_id,
                memo=memo,
                strict=True,
                stop_at=stop_target,
            )
            if folder_id in ancestors:
                return "above"

        if inside_unprovable:
            raise _AncestryUnknown(folder_id)
        return "outside"

    @classmethod
    async def _build_scope_chain(
        cls,
        http: httpx.AsyncClient,
        *,
        drive_id: str,
        item: Mapping[str, Any],
        memo: _Ancestry,
    ) -> tuple[str, ...]:
        """Return ``(drive:<id>, folder:<drive>:<parent>, ...)`` for an item."""
        chain: list[str] = [_drive_scope_id(drive_id)]
        if _parent_is_drive_root(item):
            return tuple(chain)
        parent_id = _parent_id_of(item)
        if parent_id is not None:
            parent_scope = _folder_scope_id(drive_id, parent_id)
            if parent_scope not in chain:
                chain.append(parent_scope)
            uppers = await cls._walk_up(
                http, drive_id=drive_id, start_id=parent_id, memo=memo, strict=False
            )
            for ancestor_id in uppers:
                scope = _folder_scope_id(drive_id, ancestor_id)
                if scope not in chain:
                    chain.append(scope)
        return tuple(chain)

    @classmethod
    async def _fetch_permissions(
        cls, http: httpx.AsyncClient, *, drive_id: str, item_id: str
    ) -> list[dict[str, Any]] | None:
        """Fetch an item's effective permissions with bounded retry; ``None`` = fail closed.

        Authentication failures (HTTP 401 ``onedrive_auth_error``) are re-raised
        immediately rather than downgraded to a per-item skip, because a revoked
        token invalidates the entire run (INV-4).
        """
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                return await api.list_item_permissions(http, drive_id=drive_id, item_id=item_id)
            except ConnectorError as exc:
                if exc.code == "onedrive_auth_error":
                    raise
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "onedrive.acl_fetch_failed",
                        drive_id=drive_id,
                        item_id=item_id,
                        code=exc.code,
                    )
                    return None
        return None  # pragma: no cover

    @classmethod
    async def _fetch_doc(
        cls,
        http: httpx.AsyncClient,
        *,
        drive_id: str,
        item: Mapping[str, Any],
        scope_chain: tuple[str, ...],
        ctx: AclMappingContext | None,
        cap: int,
    ) -> FetchedDoc | None:
        """Fetch one OneDrive file's content + mirrored permissions → :class:`FetchedDoc`.

        Returns ``None`` if the file is unsupported or exceeds ``cap``.
        Raises :class:`_AclUnavailable` if permissions could not be fetched.
        """
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            return None
        classified = _classify_file_content(item)
        if classified is None:
            get_logger(__name__).info(
                "onedrive.skip_unsupported", drive_id=drive_id, item_id=item_id
            )
            return None
        kind, stored_mime = classified

        size = _declared_size(item)
        if size is not None and size > cap:
            get_logger(__name__).info(
                "onedrive.skip_oversize", drive_id=drive_id, item_id=item_id, size=size
            )
            return None

        payload = await api.download_item_content(
            http, drive_id=drive_id, item_id=item_id, max_bytes=cap
        )
        if payload is None:
            get_logger(__name__).info("onedrive.skip_oversize", drive_id=drive_id, item_id=item_id)
            return None

        permissions = await cls._fetch_permissions(http, drive_id=drive_id, item_id=item_id)
        if permissions is None:
            raise _AclUnavailable(item_id)

        raw_acl: dict[str, object] = {
            "permissions": permissions,
            "inheritedPermissionsDisabled": (
                item.get("inheritedPermissionsDisabled") is True
                or item.get("hasUniquePermissions") is True
            ),
        }
        effective_ctx = (
            ctx
            if ctx is not None
            else AclMappingContext(
                email_to_user_id=MappingProxyType({}),
                evaluated_at=datetime.fromtimestamp(0, tz=UTC),
            )
        )
        principals = cls.map_acl(raw_acl, effective_ctx)

        text = ""
        data: bytes | None = None
        if kind == "html":
            text = _extract_html_text(payload.decode("utf-8", errors="replace"))
        elif kind == "text":
            text = payload.decode("utf-8", errors="replace")
        else:
            data = payload

        name = item.get("name")
        title = name if isinstance(name, str) and name else item_id
        modified_at = _parse_iso_utc(item.get("lastModifiedDateTime")) or _parse_iso_utc(
            item.get("createdDateTime")
        )

        return FetchedDoc(
            title=title,
            text=text,
            url=_item_web_url(item, drive_id=drive_id, item_id=item_id),
            external_id=_item_external_id(drive_id, item_id),
            modified_at=modified_at,
            acl=SourceAcl(principals=principals, scope_ids=frozenset(scope_chain)),
            data=data,
            mime_type=stored_mime,
        )

    @classmethod
    async def _refetch_folder_scope(
        cls,
        http: httpx.AsyncClient,
        *,
        drive_id: str,
        root_id: str | None,
        recursive: bool,
        ctx: AclMappingContext | None,
        cap: int,
        budget: int,
        memo: _Ancestry,
    ) -> tuple[list[FetchedDoc], int, bool]:
        """Re-examine descendants of a changed container (budget-bounded, ADR-0019 §3)."""
        docs: list[FetchedDoc] = []
        used = 0
        base_chain: tuple[str, ...]
        if root_id is None:
            base_chain = (_drive_scope_id(drive_id),)
        else:
            try:
                folder_item = await api.get_item(http, drive_id=drive_id, item_id=root_id)
            except ConnectorError as exc:
                if exc.code == "onedrive_auth_error":
                    raise
                return [], used, False
            if folder_item is None:
                return [], used, True
            ancestors = await cls._build_scope_chain(
                http, drive_id=drive_id, item=folder_item, memo=memo
            )
            base_chain = tuple(dict.fromkeys((*ancestors, _folder_scope_id(drive_id, root_id))))

        try:
            files, chains = await cls._walk_folder_tree(
                http,
                drive_id=drive_id,
                folder_id=root_id,
                recursive=recursive,
                base_chain=base_chain,
            )
        except ConnectorError as exc:
            if exc.code == "onedrive_auth_error":
                raise
            return [], used, False

        for item in files:
            if used >= budget:
                return docs, used, False
            used += 1
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id:
                continue
            try:
                doc = await cls._fetch_doc(
                    http,
                    drive_id=drive_id,
                    item=item,
                    scope_chain=chains.get(item_id, base_chain),
                    ctx=ctx,
                    cap=cap,
                )
            except _AclUnavailable:
                return docs, used, False
            if doc is None:
                continue
            docs.append(doc)
        return docs, used, True


__all__ = ("OneDriveConnector",)
