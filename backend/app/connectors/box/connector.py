"""The Box connector — read-only sync, collaborator ACL mirroring & Events incremental sync.

Issue #1155, ADR-0019 §2/§3/§5. The single module boundary that talks to Box
(ADR-0004): plain httpx against Box Content API v2 over the framework's guarded,
authenticated ``run.http`` — no vendor SDK, no vault/DB/config-secret access
from connector code (ADR-0019 §4 prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Box OAuth 2.0 endpoints + pinned host set
  (``account.box.com``, ``api.box.com``, ``dl.boxcloud.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe
  (``GET /2.0/users/me``);
* ``sync(source, run)`` — full read-only enumeration of configured Box folders
  (folders, supported files under byte cap, custom metadata templates, comments,
  and Box deep links), capturing the ``/2.0/events`` ``stream_position`` cursor
  **before** enumeration begins;
* ``fetch_changes(source, cursor, run)`` — incremental ``/2.0/events``
  ``stream_position`` replay yielding atomic :class:`SyncPage` batches, handling
  trashed/deleted items, folder collaboration & move cascades
  (``stale_scope_ids`` + budget-bounded descendant re-examination), and
  fail-closed ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed owner + collaborator allow-list
  mapping (failing closed on unexpanded groups and open/company shared links per
  INV-2; :mod:`app.connectors.box.acl`).
"""

from __future__ import annotations

import json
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
from app.connectors.box import api
from app.connectors.box.acl import map_acl as _map_acl_impl
from app.connectors.oauth import OAuthSpec
from app.core.logging import get_logger
from app.domain.entities import Source

# Default Box web app origin for clickable deep links (never dialled by API).
_DEFAULT_SITE_URL = "https://app.box.com"

# Box folder IDs are numeric strings ("0" is the root "All Files" folder).
_FOLDER_ID_RE = re.compile(r"^[0-9]{1,32}$")

# Whitespace normalization for extracted HTML/Box Note text.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Binary formats passed through to Lumen's ingestion pipeline (#21).
_BINARY_EXT_MIMES = MappingProxyType(
    {
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
)

# Text-extractable formats converted directly to readable text with metadata & comments.
_TEXT_EXT_MIMES = MappingProxyType(
    {
        "txt": "text/plain",
        "md": "text/markdown",
        "markdown": "text/markdown",
        "csv": "text/plain",
        "json": "text/plain",
        "html": "text/plain",
        "htm": "text/plain",
        "boxnote": "text/plain",
    }
)

# Tags whose contents are excluded when extracting HTML files.
_SKIP_HTML_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})

# Box internal metadata keys omitted from rendered custom metadata fields.
_INTERNAL_METADATA_KEYS = frozenset(
    {"$id", "$type", "$parent", "$version", "$typeVersion", "$canEdit", "$scope", "$template"}
)

# Box item statuses indicating removal from active content.
_DELETED_ITEM_STATUSES = frozenset({"trashed", "deleted"})

# Box read-only / audit-only event types that never alter content or ACLs.
_NOOP_EVENT_TYPES = frozenset(
    {
        "ITEM_PREVIEW",
        "ITEM_DOWNLOAD",
        "ITEM_OPEN",
        "LOGIN",
        "LOGOUT",
        "LOCK_CREATE",
        "LOCK_DESTROY",
        "COMMENT_VIEW",
    }
)

# Box event types signaling deletion or trash.
_DELETE_EVENT_TYPES = frozenset({"ITEM_TRASH", "ITEM_DELETE", "ITEM_PERMANENTLY_DELETE"})

# Box event types signaling collaboration, sharing, move, or restore cascades.
_CASCADE_EVENT_TYPES = frozenset(
    {
        "COLLAB_ADD",
        "COLLAB_INVITE",
        "COLLAB_REMOVE",
        "COLLAB_ROLE_CHANGE",
        "COLLAB_UPDATE",
        "ITEM_SHARED_CREATE",
        "ITEM_SHARED_UPDATE",
        "ITEM_SHARED_UNSHARE",
        "ITEM_MOVE",
        "ITEM_UNDELETE_VIA_TRASH",
    }
)

# Box event types signaling file/folder content, metadata, or name updates.
_MUTATION_EVENT_TYPES = frozenset(
    {
        "ITEM_CREATE",
        "ITEM_UPLOAD",
        "ITEM_RENAME",
        "ITEM_COPY",
        "ITEM_MODIFY",
        "METADATA_INSTANCE_CREATE",
        "METADATA_INSTANCE_UPDATE",
        "METADATA_INSTANCE_DELETE",
    }
)

# Box event types signaling file comments.
_COMMENT_EVENT_TYPES = frozenset({"COMMENT_CREATE", "COMMENT_DELETE"})

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "folder_ids",
        "site_url",
        "include_comments",
        "include_metadata",
        "collection_id",
    }
)

# Bounded collaboration-fetch retries per file/folder (ADR-0019 §2 fail closed).
_ACL_FETCH_ATTEMPTS = 2

# Cascade re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Upper bound on folder recursion depth (cycle/defect guard).
_MAX_FOLDER_DEPTH = 64

# Upper bound on incremental event pages per run.
_MAX_EVENT_PAGES = 200

# Cursor schema version.
_CURSOR_VERSION = 1


class _AclUnavailable(Exception):
    """A file or ancestor folder's collaborations could not be fetched (fail closed)."""


@dataclass(frozen=True, slots=True)
class _BoxConfig:
    """Validated Box source configuration."""

    folder_ids: tuple[str, ...]
    site_url: str
    include_comments: bool
    include_metadata: bool


@dataclass(slots=True)
class _RunCache:
    """Per-run memo of fetched folder collaborations to avoid redundant API calls."""

    folder_collaborations: dict[str, list[dict[str, object]] | None] = field(default_factory=dict)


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
        if self._skip_depth == 0 and lower in {"p", "div", "br", "li", "tr", "h1", "h2", "h3"}:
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


def _extract_boxnote_text(raw_json: str) -> str:
    """Extract readable text from a Box Note (``.boxnote``) JSON payload."""
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return _normalize_ws(raw_json)
    if not isinstance(parsed, Mapping):
        return ""
    atext = parsed.get("atext")
    if isinstance(atext, Mapping) and isinstance(atext.get("text"), str):
        return _normalize_ws(atext["text"])
    # Newer ProseMirror-based Box Notes store text under ``doc.content``.
    parts: list[str] = []

    def _walk(node: object) -> None:
        if isinstance(node, Mapping):
            text_val = node.get("text")
            if isinstance(text_val, str):
                parts.append(text_val)
            children = node.get("content")
            if isinstance(children, list):
                for child in children:
                    _walk(child)
                if node.get("type") in {"paragraph", "heading", "list_item", "blockquote"}:
                    parts.append("\n")
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(parsed.get("doc"))
    return _normalize_ws("".join(parts))


def _validate_site_url(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ConnectorConfigError("site_url must be a non-empty https URL")
    trimmed = raw.strip().rstrip("/")
    parsed = urlsplit(trimmed)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or "@" in parsed.netloc
        or parsed.query
        or parsed.fragment
    ):
        raise ConnectorConfigError(
            "site_url must be a plain https:// URL without credentials or query"
        )
    return trimmed


def _parse_config(config: Mapping[str, object]) -> _BoxConfig:
    """Validate and parse Box connector config; raises ConnectorConfigError (INV-8)."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown box config keys: {', '.join(unknown)}")

    raw_folders = config.get("folder_ids")
    if not isinstance(raw_folders, list) or not raw_folders:
        raise ConnectorConfigError("folder_ids must be a non-empty list of Box folder IDs")

    seen: set[str] = set()
    normalized_folders: list[str] = []
    for item in raw_folders:
        if not isinstance(item, str):
            raise ConnectorConfigError("each folder_ids entry must be a string")
        folder_id = item.strip()
        if not _FOLDER_ID_RE.match(folder_id):
            raise ConnectorConfigError(f"invalid box folder_id {item!r} (must be numeric)")
        if folder_id not in seen:
            seen.add(folder_id)
            normalized_folders.append(folder_id)

    site_url_raw = config.get("site_url")
    site_url = _validate_site_url(site_url_raw) if site_url_raw is not None else _DEFAULT_SITE_URL

    include_comments = config.get("include_comments", True)
    if not isinstance(include_comments, bool):
        raise ConnectorConfigError("include_comments must be a boolean")

    include_metadata = config.get("include_metadata", True)
    if not isinstance(include_metadata, bool):
        raise ConnectorConfigError("include_metadata must be a boolean")

    return _BoxConfig(
        folder_ids=tuple(normalized_folders),
        site_url=site_url,
        include_comments=include_comments,
        include_metadata=include_metadata,
    )


def _encode_cursor(stream_position: str, folder_ids: tuple[str, ...]) -> str:
    return json.dumps(
        {
            "v": _CURSOR_VERSION,
            "stream_position": stream_position,
            "folder_ids": sorted(folder_ids),
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(cursor: str, *, expected_folders: tuple[str, ...]) -> str:
    """Decode and validate a Box events cursor; raises CursorExpiredError on mismatch."""
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("box cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("box cursor version mismatch")
    pos = parsed.get("stream_position")
    if not isinstance(pos, str) or not pos.strip():
        raise CursorExpiredError("box cursor missing stream_position")
    stored_folders = parsed.get("folder_ids")
    if not isinstance(stored_folders, list) or sorted(stored_folders) != sorted(expected_folders):
        raise CursorExpiredError("box cursor folder scope no longer matches config")
    return pos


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


def _file_deep_link(file_id: str, *, site_url: str) -> str:
    return f"{site_url}/file/{quote(file_id, safe='')}"


def _file_extension(file_obj: Mapping[str, Any]) -> str:
    ext = file_obj.get("extension")
    if isinstance(ext, str) and ext.strip():
        return ext.strip().lstrip(".").lower()
    name = file_obj.get("name")
    if isinstance(name, str) and "." in name:
        return name.rsplit(".", 1)[-1].strip().lower()
    return ""


def _extract_ancestors(item: Mapping[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return ``(ancestor_folder_ids, ancestor_folder_names)`` in root-to-parent order."""
    ids: list[str] = []
    names: list[str] = []
    seen: set[str] = set()

    path_collection = item.get("path_collection")
    if isinstance(path_collection, Mapping):
        entries = path_collection.get("entries")
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                anc_id = entry.get("id")
                if isinstance(anc_id, str) and anc_id and anc_id not in seen:
                    seen.add(anc_id)
                    ids.append(anc_id)
                    anc_name = entry.get("name")
                    names.append(anc_name if isinstance(anc_name, str) and anc_name else anc_id)

    parent = item.get("parent")
    if isinstance(parent, Mapping):
        parent_id = parent.get("id")
        if isinstance(parent_id, str) and parent_id and parent_id not in seen:
            seen.add(parent_id)
            ids.append(parent_id)
            parent_name = parent.get("name")
            names.append(parent_name if isinstance(parent_name, str) and parent_name else parent_id)

    return tuple(ids), tuple(names)


def _item_in_configured_scope(
    item: Mapping[str, Any],
    *,
    configured_folders: frozenset[str],
) -> bool:
    """True when ``item`` sits inside (or equals) one of ``configured_folders``."""
    if "0" in configured_folders:
        return True
    item_id = item.get("id")
    if item.get("type") == "folder" and isinstance(item_id, str) and item_id in configured_folders:
        return True
    ancestor_ids, _ = _extract_ancestors(item)
    return any(anc_id in configured_folders for anc_id in ancestor_ids)


def _format_metadata_section(metadata_entries: list[dict[str, Any]]) -> str:
    """Render Box custom metadata template instances into readable Markdown."""
    blocks: list[str] = []
    for entry in metadata_entries:
        template = entry.get("$template")
        heading = str(template) if isinstance(template, str) and template else "Custom Metadata"
        lines: list[str] = []
        for key in sorted(entry.keys()):
            if key in _INTERNAL_METADATA_KEYS or key.startswith("$"):
                continue
            val = entry[key]
            if val is None or val == "":
                continue
            if isinstance(val, list):
                rendered = ", ".join(str(v) for v in val)
            elif isinstance(val, Mapping):
                rendered = json.dumps(val, sort_keys=True)
            else:
                rendered = str(val)
            lines.append(f"- {key}: {rendered}")
        if lines:
            blocks.append(f"### {heading}\n" + "\n".join(lines))
    return "\n\n".join(blocks)


def _format_comments_section(comments: list[dict[str, Any]]) -> str:
    """Render Box file comments into readable text."""
    lines: list[str] = []
    for comment in comments:
        msg = comment.get("message")
        if not isinstance(msg, str) or not msg.strip():
            continue
        author = "Unknown"
        created_by = comment.get("created_by")
        if isinstance(created_by, Mapping):
            name = created_by.get("name") or created_by.get("login")
            if isinstance(name, str) and name.strip():
                author = name.strip()
        created_at = comment.get("created_at")
        stamp = f" ({created_at})" if isinstance(created_at, str) and created_at else ""
        lines.append(f"- {author}{stamp}: {msg.strip()}")
    return "\n".join(lines)


def _decode_text_payload(payload: bytes, *, ext: str) -> str:
    raw = payload.decode("utf-8", errors="replace")
    if ext in {"html", "htm"}:
        return _extract_html_text(raw)
    if ext == "boxnote":
        return _extract_boxnote_text(raw)
    return raw.strip()


def _resolve_event_target(
    event: Mapping[str, Any],
) -> tuple[str | None, str | None, dict[str, Any]]:
    """Extract ``(item_type, item_id, item_dict)`` from a Box event entry."""
    source = event.get("source")
    if not isinstance(source, dict):
        return None, None, {}
    source_type = source.get("type")
    if source_type in {"collaboration", "comment"}:
        nested = source.get("item")
        if isinstance(nested, dict):
            item_type = nested.get("type")
            item_id = nested.get("id")
            return (
                item_type if isinstance(item_type, str) and item_type else None,
                item_id if isinstance(item_id, str) and item_id else None,
                nested,
            )
        return None, None, {}
    item_id = source.get("id")
    return (
        source_type if isinstance(source_type, str) and source_type else None,
        item_id if isinstance(item_id, str) and item_id else None,
        source,
    )


@dataclass(frozen=True, eq=False, repr=False)
class BoxConnector:
    """Managed read-only Box connector (Issue #1155, ADR-0019)."""

    name = "box"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise Box source config (INV-8)."""
        parsed = _parse_config(config)
        out: dict[str, object] = {
            "folder_ids": list(parsed.folder_ids),
            "include_comments": parsed.include_comments,
            "include_metadata": parsed.include_metadata,
        }
        if parsed.site_url != _DEFAULT_SITE_URL or "site_url" in config:
            out["site_url"] = parsed.site_url
        return out

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Box OAuth 2.0 endpoints + pinned host set (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://account.box.com/api/oauth2/authorize",
            token_url="https://api.box.com/oauth2/token",
            scopes=("root_readonly",),
            client_id=get_settings().box_oauth_client_id,
            client_secret=get_settings().box_oauth_client_secret,
            allowed_hosts=("account.box.com", "api.box.com", "dl.boxcloud.com"),
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange Box identity probe (``GET /2.0/users/me``)."""
        return await api.fetch_me_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed Box owner + collaborator allow-list mapping."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe (``GET /2.0/users/me``); reports faults, never raises."""
        try:
            email = await api.fetch_me_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of configured Box folders (ADR-0019 §3 bootstrap).

        Captures the Box ``/2.0/events`` ``stream_position`` cursor **before**
        enumeration begins so the first incremental replay covers any mutations
        during the full walk.
        """
        from app.core.config import get_settings

        cap = get_settings().box_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = run.acl_context
        cache = _RunCache()

        # 1. Capture baseline stream_position BEFORE enumeration begins.
        stream_position = await api.get_current_stream_position(run.http)
        baseline_cursor = _encode_cursor(stream_position, cfg.folder_ids)

        # 2. Walk each configured root folder recursively.
        files: list[dict[str, Any]] = []
        file_ancestors: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
        seen_folders: set[str] = set()
        seen_files: set[str] = set()

        for root_folder_id in cfg.folder_ids:
            root_info = await api.get_folder(run.http, root_folder_id)
            root_status = root_info.get("item_status")
            if isinstance(root_status, str) and root_status in _DELETED_ITEM_STATUSES:
                continue
            root_anc_ids, root_anc_names = _extract_ancestors(root_info)
            root_name = root_info.get("name")
            label = root_name if isinstance(root_name, str) and root_name else root_folder_id
            await cls._walk_folder_tree(
                run.http,
                folder_id=root_folder_id,
                ancestor_ids=(*root_anc_ids, root_folder_id),
                ancestor_names=(*root_anc_names, label),
                seen_folders=seen_folders,
                seen_files=seen_files,
                files=files,
                file_ancestors=file_ancestors,
                depth=0,
            )

        # 3. Fetch collaborations, content, metadata & comments per file.
        docs: list[FetchedDoc] = []
        skipped = 0
        for file_obj in files:
            file_id = file_obj.get("id")
            if not isinstance(file_id, str) or not file_id:
                skipped += 1
                continue
            anc_ids, anc_names = file_ancestors.get(file_id, _extract_ancestors(file_obj))
            try:
                built = await cls._build_file_docs(
                    run.http,
                    file_obj,
                    cfg=cfg,
                    ancestor_ids=anc_ids,
                    ancestor_names=anc_names,
                    ctx=ctx,
                    cap=cap,
                    cache=cache,
                )
            except _AclUnavailable:
                skipped += 1
                continue
            if not built:
                skipped += 1
                continue
            docs.extend(built)

        return FullSyncResult(
            docs=tuple(docs),
            baseline_cursor=baseline_cursor,
            skipped_count=skipped,
        )

    # --- incremental sync ----------------------------------------------------

    @classmethod
    async def fetch_changes(
        cls, source: Source, cursor: str, run: ConnectorRun
    ) -> AsyncIterator[SyncPage]:
        """Incremental Box ``/2.0/events`` ``stream_position`` replay (ADR-0019 §3).

        Yields one :class:`SyncPage` per Box events page so the framework can
        commit upserts, deletions, ``stale_scope_ids`` stamps, and ``next_cursor``
        atomically. Handles:

        * trashed/deleted files → ``deleted_external_ids`` (file + context doc);
        * trashed/deleted/moved/re-permissioned folders → ``stale_scope_ids`` +
          budget-bounded descendant re-examination;
        * missing metadata, descendant enumeration failure, budget exhaustion,
          or unreadable collaborations → ``PageIntegrity.INCOMPLETE``;
        * invalid/scope-mismatched/HTTP-410 cursor → :class:`CursorExpiredError`
          before any page is yielded.
        """
        from app.core.config import get_settings

        cap = get_settings().box_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = run.acl_context
        current_pos = _decode_cursor(cursor, expected_folders=cfg.folder_ids)
        configured_folders = frozenset(cfg.folder_ids)
        cache = _RunCache()
        seen_event_ids: set[str] = set()
        refetch_budget = _CASCADE_REFETCH_BUDGET

        for _ in range(_MAX_EVENT_PAGES):
            payload = await api.get_events_page(run.http, stream_position=current_pos)
            raw_next = payload.get("next_stream_position")
            if isinstance(raw_next, int) and not isinstance(raw_next, bool):
                next_pos = str(raw_next)
            elif isinstance(raw_next, str) and raw_next.strip():
                next_pos = raw_next.strip()
            else:
                raise ConnectorError(
                    "box events page missing next_stream_position",
                    code="box_api_error",
                )

            raw_entries = payload.get("entries")
            entries = raw_entries if isinstance(raw_entries, list) else []

            upserts: list[FetchedDoc] = []
            upserted_ids: set[str] = set()
            deleted: set[str] = set()
            stale_scopes: set[str] = set()
            cascade_folders: list[str] = []
            cascade_folder_set: set[str] = set()
            incomplete = False

            for entry in entries:
                if not isinstance(entry, dict):
                    incomplete = True
                    continue

                event_id = entry.get("event_id")
                if isinstance(event_id, str) and event_id:
                    if event_id in seen_event_ids:
                        continue
                    seen_event_ids.add(event_id)

                event_type = entry.get("event_type")
                if not isinstance(event_type, str) or not event_type:
                    incomplete = True
                    continue
                if event_type in _NOOP_EVENT_TYPES:
                    continue

                target_type, target_id, target_obj = _resolve_event_target(entry)
                target_status = target_obj.get("item_status")

                # 1. Explicit deletions / trash.
                if event_type in _DELETE_EVENT_TYPES or (
                    isinstance(target_status, str) and target_status in _DELETED_ITEM_STATUSES
                ):
                    if target_type == "file" and target_id:
                        deleted.add(f"file:{target_id}")
                        deleted.add(f"file:{target_id}:context")
                    elif target_type == "folder" and target_id:
                        stale_scopes.add(f"folder:{target_id}")
                    else:
                        incomplete = True
                    continue

                # 2. Collaboration, sharing, move, or restore events.
                if event_type in _CASCADE_EVENT_TYPES:
                    if target_type == "folder" and target_id:
                        stale_scopes.add(f"folder:{target_id}")
                        cache.folder_collaborations.pop(target_id, None)
                        if target_id not in cascade_folder_set:
                            cascade_folder_set.add(target_id)
                            cascade_folders.append(target_id)
                    elif target_type == "file" and target_id:
                        ok = await cls._refresh_file_event(
                            run.http,
                            file_id=target_id,
                            cfg=cfg,
                            configured_folders=configured_folders,
                            ctx=ctx,
                            cap=cap,
                            cache=cache,
                            upserts=upserts,
                            upserted_ids=upserted_ids,
                            deleted=deleted,
                        )
                        if not ok:
                            incomplete = True
                    else:
                        incomplete = True
                    continue

                # 3. File/folder content, metadata, rename, copy, upload events.
                if event_type in _MUTATION_EVENT_TYPES:
                    if target_type == "file" and target_id:
                        ok = await cls._refresh_file_event(
                            run.http,
                            file_id=target_id,
                            cfg=cfg,
                            configured_folders=configured_folders,
                            ctx=ctx,
                            cap=cap,
                            cache=cache,
                            upserts=upserts,
                            upserted_ids=upserted_ids,
                            deleted=deleted,
                        )
                        if not ok:
                            incomplete = True
                    elif target_type == "folder" and target_id:
                        stale_scopes.add(f"folder:{target_id}")
                        if target_id not in cascade_folder_set:
                            cascade_folder_set.add(target_id)
                            cascade_folders.append(target_id)
                    else:
                        incomplete = True
                    continue

                # 4. Comment events on files.
                if event_type in _COMMENT_EVENT_TYPES:
                    if target_type == "file" and target_id:
                        if cfg.include_comments:
                            ok = await cls._refresh_file_event(
                                run.http,
                                file_id=target_id,
                                cfg=cfg,
                                configured_folders=configured_folders,
                                ctx=ctx,
                                cap=cap,
                                cache=cache,
                                upserts=upserts,
                                upserted_ids=upserted_ids,
                                deleted=deleted,
                            )
                            if not ok:
                                incomplete = True
                    else:
                        incomplete = True
                    continue

                # Unrecognized event type ⇒ fail closed.
                if target_type == "folder" and target_id:
                    stale_scopes.add(f"folder:{target_id}")
                incomplete = True

            # Re-examine cascaded folders under the per-run refetch budget.
            for folder_id in cascade_folders:
                refetched, used, complete = await cls._refetch_folder_cascade(
                    run.http,
                    folder_id=folder_id,
                    cfg=cfg,
                    configured_folders=configured_folders,
                    ctx=ctx,
                    cap=cap,
                    cache=cache,
                    already_emitted=upserted_ids,
                    budget=refetch_budget,
                )
                refetch_budget -= used
                upserts.extend(refetched)
                if not complete:
                    incomplete = True

            next_cursor = _encode_cursor(next_pos, cfg.folder_ids)
            yield SyncPage(
                upserts=tuple(upserts),
                deleted_external_ids=frozenset(deleted),
                next_cursor=next_cursor,
                stale_scope_ids=frozenset(stale_scopes),
                integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
            )

            if not entries or next_pos == current_pos:
                return
            current_pos = next_pos

        raise ConnectorError(
            "box events pagination exceeded safety limit",
            code="box_api_error",
        )

    # --- helpers -------------------------------------------------------------

    @classmethod
    async def _walk_folder_tree(
        cls,
        http: httpx.AsyncClient,
        *,
        folder_id: str,
        ancestor_ids: tuple[str, ...],
        ancestor_names: tuple[str, ...],
        seen_folders: set[str],
        seen_files: set[str],
        files: list[dict[str, Any]],
        file_ancestors: dict[str, tuple[tuple[str, ...], tuple[str, ...]]],
        depth: int,
    ) -> None:
        """Recursively enumerate active files and subfolders under ``folder_id``."""
        if folder_id in seen_folders or depth > _MAX_FOLDER_DEPTH:
            return
        seen_folders.add(folder_id)

        items = await api.list_folder_items(http, folder_id)
        for item in items:
            item_status = item.get("item_status")
            if isinstance(item_status, str) and item_status in _DELETED_ITEM_STATUSES:
                continue
            item_type = item.get("type")
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id:
                continue
            if item_type == "folder":
                sub_name = item.get("name")
                label = sub_name if isinstance(sub_name, str) and sub_name else item_id
                await cls._walk_folder_tree(
                    http,
                    folder_id=item_id,
                    ancestor_ids=(*ancestor_ids, item_id),
                    ancestor_names=(*ancestor_names, label),
                    seen_folders=seen_folders,
                    seen_files=seen_files,
                    files=files,
                    file_ancestors=file_ancestors,
                    depth=depth + 1,
                )
            elif item_type == "file":
                if item_id in seen_files:
                    continue
                seen_files.add(item_id)
                files.append(item)
                file_ancestors[item_id] = (ancestor_ids, ancestor_names)

    @classmethod
    async def _fetch_folder_collaborations(
        cls,
        http: httpx.AsyncClient,
        *,
        folder_id: str,
        cache: _RunCache,
    ) -> list[dict[str, object]] | None:
        """Fetch and memoize one folder's collaborations with bounded retry."""
        # Box virtual root folder "0" ("All Files") cannot carry collaborations.
        if folder_id == "0":
            return []
        if folder_id in cache.folder_collaborations:
            return cache.folder_collaborations[folder_id]
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                raw_collabs = await api.list_folder_collaborations(http, folder_id)
                normalized = [
                    api.normalize_collaboration(entry, inherited=True) for entry in raw_collabs
                ]
                cache.folder_collaborations[folder_id] = normalized
                return normalized
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "box.folder_acl_fetch_failed",
                        folder_id=folder_id,
                        code=exc.code,
                    )
                    cache.folder_collaborations[folder_id] = None
                    return None
        return None  # pragma: no cover — loop always returns

    @classmethod
    async def _fetch_file_collaborations(
        cls,
        http: httpx.AsyncClient,
        *,
        file_id: str,
    ) -> list[dict[str, object]] | None:
        """Fetch a file's direct collaborations with bounded retry."""
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                raw_collabs = await api.list_file_collaborations(http, file_id)
                return [
                    api.normalize_collaboration(entry, inherited=False) for entry in raw_collabs
                ]
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "box.file_acl_fetch_failed",
                        file_id=file_id,
                        code=exc.code,
                    )
                    return None
        return None  # pragma: no cover — loop always returns

    @classmethod
    async def _build_file_docs(
        cls,
        http: httpx.AsyncClient,
        file_obj: Mapping[str, Any],
        *,
        cfg: _BoxConfig,
        ancestor_ids: tuple[str, ...],
        ancestor_names: tuple[str, ...],
        ctx: AclMappingContext | None,
        cap: int,
        cache: _RunCache,
    ) -> list[FetchedDoc]:
        """Build domain :class:`FetchedDoc`(s) for one Box file; empty list = skipped."""
        file_id = file_obj.get("id")
        if not isinstance(file_id, str) or not file_id:
            return []

        item_status = file_obj.get("item_status")
        if isinstance(item_status, str) and item_status in _DELETED_ITEM_STATUSES:
            return []

        ext = _file_extension(file_obj)
        binary_mime = _BINARY_EXT_MIMES.get(ext)
        text_mime = _TEXT_EXT_MIMES.get(ext)
        if binary_mime is None and text_mime is None:
            get_logger(__name__).info(
                "box.skip_unsupported_file",
                file_id=file_id,
                extension=ext,
            )
            return []

        declared_size = file_obj.get("size")
        if isinstance(declared_size, int) and declared_size > cap:
            get_logger(__name__).info(
                "box.skip_oversize_file",
                file_id=file_id,
                size=declared_size,
            )
            return []

        # Collect direct file collaborations + waterfall ancestor folder collaborations.
        # Any failed fetch fails closed via _AclUnavailable (ADR-0019 §2).
        direct_collabs = await cls._fetch_file_collaborations(http, file_id=file_id)
        if direct_collabs is None:
            raise _AclUnavailable(file_id)

        all_collabs: list[dict[str, object]] = list(direct_collabs)
        for anc_id in ancestor_ids:
            folder_collabs = await cls._fetch_folder_collaborations(
                http, folder_id=anc_id, cache=cache
            )
            if folder_collabs is None:
                raise _AclUnavailable(file_id)
            all_collabs.extend(folder_collabs)

        effective_ctx = (
            ctx
            if ctx is not None
            else AclMappingContext(
                email_to_user_id=MappingProxyType({}),
                evaluated_at=datetime.fromtimestamp(0, tz=UTC),
            )
        )
        raw_acl: dict[str, object] = {
            "item_status": item_status if isinstance(item_status, str) else "active",
            "owner": file_obj.get("owned_by"),
            "collaborations": all_collabs,
            "shared_link": file_obj.get("shared_link"),
        }
        principals = cls.map_acl(raw_acl, effective_ctx)
        scope_ids = frozenset(f"folder:{anc_id}" for anc_id in ancestor_ids)
        source_acl = SourceAcl(principals=principals, scope_ids=scope_ids)

        # Download content under byte cap (streamed, never truncated).
        payload = await api.download_file_content(http, file_id, max_bytes=cap)
        if payload is None:
            get_logger(__name__).info("box.skip_oversize_file", file_id=file_id)
            return []

        raw_name = file_obj.get("name")
        title = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else file_id
        file_url = _file_deep_link(file_id, site_url=cfg.site_url)
        modified_at = _parse_iso_utc(file_obj.get("content_modified_at")) or _parse_iso_utc(
            file_obj.get("modified_at")
        )

        # Optional Box metadata templates & comments.
        metadata_text = ""
        if cfg.include_metadata:
            metadata_entries = await api.list_file_metadata(http, file_id)
            metadata_text = _format_metadata_section(metadata_entries)

        comments_text = ""
        if cfg.include_comments:
            comments = await api.list_file_comments(http, file_id)
            comments_text = _format_comments_section(comments)

        description = file_obj.get("description")
        desc_text = description.strip() if isinstance(description, str) else ""
        breadcrumb = " > ".join(ancestor_names) if ancestor_names else "All Files"

        if text_mime is not None:
            body_text = _decode_text_payload(payload, ext=ext)
            sections = [f"Path: {breadcrumb}", f"# {title}"]
            if desc_text:
                sections.append(desc_text)
            if body_text:
                sections.append(body_text)
            if metadata_text:
                sections.append(f"## Metadata\n\n{metadata_text}")
            if comments_text:
                sections.append(f"## Comments\n\n{comments_text}")
            return [
                FetchedDoc(
                    title=title,
                    text="\n\n".join(sections),
                    url=file_url,
                    external_id=f"file:{file_id}",
                    modified_at=modified_at,
                    acl=source_acl,
                    mime_type="text/plain",
                )
            ]

        # Binary passthrough file + optional companion doc for metadata/comments.
        assert binary_mime is not None  # noqa: S101 — mutually exclusive with text_mime
        docs: list[FetchedDoc] = [
            FetchedDoc(
                title=title,
                text="",
                url=file_url,
                external_id=f"file:{file_id}",
                modified_at=modified_at,
                acl=source_acl,
                data=payload,
                mime_type=binary_mime,
            )
        ]
        if desc_text or metadata_text or comments_text:
            ctx_sections = [f"Path: {breadcrumb}", f"# {title}"]
            if desc_text:
                ctx_sections.append(desc_text)
            if metadata_text:
                ctx_sections.append(f"## Metadata\n\n{metadata_text}")
            if comments_text:
                ctx_sections.append(f"## Comments\n\n{comments_text}")
            docs.append(
                FetchedDoc(
                    title=f"{title} (Metadata & Comments)",
                    text="\n\n".join(ctx_sections),
                    url=file_url,
                    external_id=f"file:{file_id}:context",
                    modified_at=modified_at,
                    acl=source_acl,
                    mime_type="text/plain",
                )
            )
        return docs

    @classmethod
    async def _refresh_file_event(
        cls,
        http: httpx.AsyncClient,
        *,
        file_id: str,
        cfg: _BoxConfig,
        configured_folders: frozenset[str],
        ctx: AclMappingContext | None,
        cap: int,
        cache: _RunCache,
        upserts: list[FetchedDoc],
        upserted_ids: set[str],
        deleted: set[str],
    ) -> bool:
        """Re-fetch one file referenced by a Box event; ``False`` = incomplete."""
        try:
            file_obj = await api.get_file(http, file_id)
        except ConnectorError:
            return False

        item_status = file_obj.get("item_status")
        if isinstance(item_status, str) and item_status in _DELETED_ITEM_STATUSES:
            deleted.add(f"file:{file_id}")
            deleted.add(f"file:{file_id}:context")
            return True

        # File must be provably inside the configured subtree; a move out is a deletion.
        if not _item_in_configured_scope(file_obj, configured_folders=configured_folders):
            deleted.add(f"file:{file_id}")
            deleted.add(f"file:{file_id}:context")
            return True

        anc_ids, anc_names = _extract_ancestors(file_obj)
        try:
            built = await cls._build_file_docs(
                http,
                file_obj,
                cfg=cfg,
                ancestor_ids=anc_ids,
                ancestor_names=anc_names,
                ctx=ctx,
                cap=cap,
                cache=cache,
            )
        except _AclUnavailable:
            return False

        for doc in built:
            if doc.external_id is not None:
                if doc.external_id in upserted_ids:
                    continue
                upserted_ids.add(doc.external_id)
            upserts.append(doc)
        return True

    @classmethod
    async def _refetch_folder_cascade(
        cls,
        http: httpx.AsyncClient,
        *,
        folder_id: str,
        cfg: _BoxConfig,
        configured_folders: frozenset[str],
        ctx: AclMappingContext | None,
        cap: int,
        cache: _RunCache,
        already_emitted: set[str],
        budget: int,
    ) -> tuple[list[FetchedDoc], int, bool]:
        """Re-examine descendants of a cascaded Box folder under ``budget``."""
        try:
            folder_info = await api.get_folder(http, folder_id)
        except ConnectorError:
            return [], 0, False

        status = folder_info.get("item_status")
        if isinstance(status, str) and status in _DELETED_ITEM_STATUSES:
            # Folder is trashed/deleted; stale_scope_ids already denied descendants.
            return [], 0, True

        # Check whether the changed folder sits inside a configured root, OR is
        # an ancestor above one of our configured roots (in which case we walk
        # only the affected configured root so sibling folders stay out of scope).
        walk_roots: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []
        if _item_in_configured_scope(folder_info, configured_folders=configured_folders):
            root_anc_ids, root_anc_names = _extract_ancestors(folder_info)
            folder_name = folder_info.get("name")
            label = folder_name if isinstance(folder_name, str) and folder_name else folder_id
            walk_roots.append((folder_id, (*root_anc_ids, folder_id), (*root_anc_names, label)))
        else:
            for cfg_root_id in cfg.folder_ids:
                try:
                    cfg_root_info = await api.get_folder(http, cfg_root_id)
                except ConnectorError:
                    return [], 0, False
                cfg_anc_ids, cfg_anc_names = _extract_ancestors(cfg_root_info)
                if folder_id in cfg_anc_ids:
                    cfg_name = cfg_root_info.get("name")
                    cfg_label = cfg_name if isinstance(cfg_name, str) and cfg_name else cfg_root_id
                    walk_roots.append(
                        (
                            cfg_root_id,
                            (*cfg_anc_ids, cfg_root_id),
                            (*cfg_anc_names, cfg_label),
                        )
                    )
        if not walk_roots:
            # Outside configured subtree (e.g. moved out or unrelated folder);
            # stale_scope_ids already denied any previously indexed descendants.
            return [], 0, True

        files: list[dict[str, Any]] = []
        file_ancestors: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
        seen_folders: set[str] = set()
        seen_files: set[str] = set()
        try:
            for walk_id, walk_anc_ids, walk_anc_names in walk_roots:
                await cls._walk_folder_tree(
                    http,
                    folder_id=walk_id,
                    ancestor_ids=walk_anc_ids,
                    ancestor_names=walk_anc_names,
                    seen_folders=seen_folders,
                    seen_files=seen_files,
                    files=files,
                    file_ancestors=file_ancestors,
                    depth=0,
                )
        except ConnectorError:
            return [], 0, False

        docs: list[FetchedDoc] = []
        used = 0
        for file_obj in files:
            file_id = file_obj.get("id")
            if not isinstance(file_id, str) or not file_id:
                continue
            ext_id = f"file:{file_id}"
            if ext_id in already_emitted:
                continue
            if used >= budget:
                return docs, used, False
            used += 1
            anc_ids, anc_names = file_ancestors.get(file_id, _extract_ancestors(file_obj))
            try:
                built = await cls._build_file_docs(
                    http,
                    file_obj,
                    cfg=cfg,
                    ancestor_ids=anc_ids,
                    ancestor_names=anc_names,
                    ctx=ctx,
                    cap=cap,
                    cache=cache,
                )
            except _AclUnavailable:
                return docs, used, False
            for doc in built:
                if doc.external_id is not None:
                    already_emitted.add(doc.external_id)
                docs.append(doc)
        return docs, used, True


__all__ = ("BoxConnector",)
