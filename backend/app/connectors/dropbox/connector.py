"""The Dropbox Business connector — read-only sync, ACL mirroring & cursor replay.

Issue #1156, ADR-0019 §2/§3/§5. The single module boundary that talks to
Dropbox (ADR-0004): plain httpx against Dropbox HTTP API v2 over the
framework's guarded, authenticated ``run.http`` — no vendor SDK, no
vault/DB/config-secret access from connector code (ADR-0019 §4 prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Dropbox OAuth 2.0 endpoints + pinned host set
  (``www.dropbox.com``, ``api.dropboxapi.com``, ``content.dropboxapi.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe
  (``POST /2/users/get_current_account``);
* ``sync(source, run)`` — full read-only enumeration of configured path/team
  namespace (files, team/shared folders, Paper documents), baseline cursor
  captured **before** enumeration begins;
* ``fetch_changes(source, cursor, run)`` — incremental
  ``files/list_folder/continue`` replay yielding atomic :class:`SyncPage`
  batches, handling ``reset`` cursor expiry (→ :class:`CursorExpiredError`),
  deleted-entry reconciliation, shared-folder membership cascades
  (``stale_scope_ids`` + budget-bounded descendant re-examination), and
  fail-closed ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed shared-folder / file member and
  owner allow-list mapper (:mod:`app.connectors.dropbox.acl`).
"""

from __future__ import annotations

import hashlib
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
from app.connectors.dropbox import api
from app.connectors.dropbox.acl import map_acl as _map_acl_impl
from app.connectors.oauth import OAuthSpec
from app.core.logging import get_logger
from app.domain.entities import Source

# Validation patterns preventing path/header injection.
_NAMESPACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

# Whitespace normalization for extracted Paper HTML exports.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Supported plain-text extensions decoded directly to UTF-8 text.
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
    }
)

# Supported HTML extensions cleaned into readable plain text.
_HTML_EXTENSIONS = frozenset({".html", ".htm"})

# Supported binary formats passed through to Lumen's ingestion pipeline.
_BINARY_EXTENSIONS = MappingProxyType(
    {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
)

# Paper / cloud-doc exportable formats accepted from Dropbox ``files/export``.
_SUPPORTED_EXPORT_FORMATS = frozenset({"markdown", "html"})

# Tags whose contents are never readable prose in HTML/Paper exports.
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_HEADING_LEVELS = MappingProxyType({"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6})
_BLOCK_TAGS = frozenset({"p", "div", "br", "section", "article", "blockquote", "pre"})

# Bounded ACL-fetch retries per shared folder or file (ADR-0019 §2 fail closed).
_ACL_FETCH_ATTEMPTS = 2

# Cascade re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Cursor schema version.
_CURSOR_VERSION = 1

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "path",
        "namespace_id",
        "include_paper",
        "include_shared_folders",
        "collection_id",
    }
)

# Allowed web hosts for canonical Dropbox preview deep links.
_DEEP_LINK_HOSTS = frozenset({"www.dropbox.com", "paper.dropbox.com"})


class _AclUnavailable(Exception):
    """A folder's or file's effective members could not be fetched (fail closed)."""


@dataclass(frozen=True, slots=True)
class _DropboxConfig:
    """Validated Dropbox Business source configuration."""

    path: str
    namespace_id: str | None
    include_paper: bool
    include_shared_folders: bool


@dataclass(slots=True)
class _RunCache:
    """Per-run call-local memo of owner email and shared-folder memberships."""

    owner: dict[str, str | None] = field(default_factory=dict)
    folder_members: dict[str, list[dict[str, object]]] = field(default_factory=dict)
    folder_hashes: dict[str, str] = field(default_factory=dict)


class _HtmlTextExtractor(HTMLParser):
    """Extract readable plain text from Dropbox Paper or HTML documents."""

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


def _normalize_dropbox_path(raw: object) -> str:
    """Validate and normalise a Dropbox folder path (``""`` for root or ``"/..."``)."""
    if not isinstance(raw, str):
        raise ConnectorConfigError("dropbox path must be a string (use '' for root)")
    trimmed = raw.strip()
    if _CONTROL_CHAR_RE.search(trimmed):
        raise ConnectorConfigError("dropbox path must not contain control characters")
    if trimmed in {"", "/"}:
        return ""
    if not trimmed.startswith("/"):
        raise ConnectorConfigError("non-empty dropbox path must start with '/'")
    if "?" in trimmed or "#" in trimmed:
        raise ConnectorConfigError("dropbox path must not contain query or fragment characters")
    cleaned = trimmed.rstrip("/")
    segments = cleaned.split("/")[1:]
    if any(seg in {"", ".", ".."} for seg in segments):
        raise ConnectorConfigError("dropbox path contains empty or traversal segments")
    return cleaned


def _parse_config(config: Mapping[str, object]) -> _DropboxConfig:
    """Validate and parse Dropbox source config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown dropbox config keys: {', '.join(unknown)}")

    if "path" not in config:
        raise ConnectorConfigError("dropbox config requires 'path' (use '' for root)")
    path = _normalize_dropbox_path(config.get("path"))

    namespace_raw = config.get("namespace_id")
    namespace_id: str | None = None
    if namespace_raw is not None:
        if not isinstance(namespace_raw, str) or not _NAMESPACE_ID_RE.match(namespace_raw):
            raise ConnectorConfigError(
                "namespace_id must be a non-empty alphanumeric/hyphen/underscore identifier"
            )
        namespace_id = namespace_raw

    include_paper = config.get("include_paper", True)
    if not isinstance(include_paper, bool):
        raise ConnectorConfigError("include_paper must be a boolean")

    include_shared_folders = config.get("include_shared_folders", True)
    if not isinstance(include_shared_folders, bool):
        raise ConnectorConfigError("include_shared_folders must be a boolean")

    return _DropboxConfig(
        path=path,
        namespace_id=namespace_id,
        include_paper=include_paper,
        include_shared_folders=include_shared_folders,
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


def _hash_permissions(permissions: list[dict[str, object]]) -> str:
    """Stable SHA-256 digest of a shared folder's normalized member permissions."""
    canonical = json.dumps(
        sorted(
            permissions,
            key=lambda p: json.dumps(p, sort_keys=True, separators=(",", ":")),
        ),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _encode_cursor(
    *,
    dropbox_cursor: str,
    shared_folder_hashes: Mapping[str, str],
    shared_folder_paths: Mapping[str, str],
) -> str:
    return json.dumps(
        {
            "v": _CURSOR_VERSION,
            "dropbox_cursor": dropbox_cursor,
            "shared_folder_hashes": {
                k: shared_folder_hashes[k] for k in sorted(shared_folder_hashes)
            },
            "shared_folder_paths": {k: shared_folder_paths[k] for k in sorted(shared_folder_paths)},
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(cursor: str) -> tuple[str, dict[str, str], dict[str, str]]:
    """Decode and validate a Dropbox cursor envelope; raises CursorExpiredError."""
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("dropbox cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("dropbox cursor version mismatch")
    dropbox_cursor = parsed.get("dropbox_cursor")
    if not isinstance(dropbox_cursor, str) or not dropbox_cursor:
        raise CursorExpiredError("dropbox cursor missing dropbox_cursor token")

    raw_hashes = parsed.get("shared_folder_hashes", {})
    raw_paths = parsed.get("shared_folder_paths", {})
    if not isinstance(raw_hashes, dict) or not isinstance(raw_paths, dict):
        raise CursorExpiredError("dropbox cursor shared folder metadata malformed")

    hashes = {
        str(k): str(v) for k, v in raw_hashes.items() if isinstance(k, str) and isinstance(v, str)
    }
    paths = {
        str(k): str(v) for k, v in raw_paths.items() if isinstance(k, str) and isinstance(v, str)
    }
    return dropbox_cursor, hashes, paths


def _doc_external_id(path_lower: str, *, namespace_id: str | None) -> str:
    """Stable identity key shared across FileMetadata and DeletedMetadata."""
    if namespace_id:
        return f"dropbox:{namespace_id}:{path_lower}"
    return f"dropbox:{path_lower}"


def _ancestor_path_scopes(path_lower: str) -> frozenset[str]:
    """Every enclosing folder path scope for ``path_lower`` (for deletion/move cascades)."""
    scopes: set[str] = set()
    current = posixpath.dirname(path_lower)
    while current and current != "/":
        scopes.add(f"path:{current}")
        parent = posixpath.dirname(current)
        if parent == current:
            break
        current = parent
    return frozenset(scopes)


def _file_deep_link(entry: Mapping[str, Any]) -> str:
    """Canonical clickable Dropbox web deep link for a file or Paper doc."""
    candidate = entry.get("preview_url")
    if isinstance(candidate, str) and candidate:
        parsed = urlsplit(candidate)
        if parsed.scheme == "https" and (parsed.hostname or "").casefold() in _DEEP_LINK_HOSTS:
            return candidate
    path_display = entry.get("path_display")
    if not isinstance(path_display, str) or not path_display:
        path_display = str(entry.get("path_lower") or "")
    name = entry.get("name")
    filename = name if isinstance(name, str) and name else posixpath.basename(path_display)
    parent = posixpath.dirname(path_display)
    if not parent or parent == "/":
        return f"{api.WEB_HOST_BASE}/home?preview={quote(filename, safe='')}"
    encoded_parent = quote(parent, safe="/")
    return f"{api.WEB_HOST_BASE}/home{encoded_parent}?preview={quote(filename, safe='')}"


def _shared_folder_id_for_entry(
    entry: Mapping[str, Any],
    *,
    path_to_sf_id: Mapping[str, str],
) -> str | None:
    """Resolve the enclosing shared folder id from ``sharing_info`` or ancestor map."""
    sharing = entry.get("sharing_info")
    if isinstance(sharing, Mapping):
        parent_sf = sharing.get("parent_shared_folder_id")
        if isinstance(parent_sf, str) and parent_sf:
            return parent_sf
        direct_sf = sharing.get("shared_folder_id")
        if isinstance(direct_sf, str) and direct_sf:
            return direct_sf
    path_lower = entry.get("path_lower")
    if isinstance(path_lower, str) and path_lower:
        current = posixpath.dirname(path_lower)
        while current and current != "/":
            found = path_to_sf_id.get(current)
            if found:
                return found
            parent = posixpath.dirname(current)
            if parent == current:
                break
            current = parent
    return None


def _is_paper_doc(entry: Mapping[str, Any]) -> bool:
    name = entry.get("name")
    lower_name = name.lower() if isinstance(name, str) else ""
    if lower_name.endswith(".paper"):
        return True
    if entry.get("is_downloadable") is False and isinstance(entry.get("export_info"), Mapping):
        return True
    return False


def _paper_export_format(entry: Mapping[str, Any]) -> str | None:
    export_info = entry.get("export_info")
    if isinstance(export_info, Mapping):
        export_as = export_info.get("export_as")
        if isinstance(export_as, str) and export_as in _SUPPORTED_EXPORT_FORMATS:
            return export_as
    name = entry.get("name")
    if isinstance(name, str) and name.lower().endswith(".paper"):
        return "markdown"
    return None


def _file_extension(entry: Mapping[str, Any]) -> str:
    name = entry.get("name")
    if not isinstance(name, str) or not name:
        return ""
    return posixpath.splitext(name.lower())[1]


@dataclass(frozen=True, eq=False, repr=False)
class DropboxConnector:
    """Managed read-only Dropbox Business connector (ADR-0019, Issue #1156)."""

    name = "dropbox"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise Dropbox Business source config (INV-8)."""
        parsed = _parse_config(config)
        out: dict[str, object] = {
            "path": parsed.path,
            "include_paper": parsed.include_paper,
            "include_shared_folders": parsed.include_shared_folders,
        }
        if parsed.namespace_id is not None:
            out["namespace_id"] = parsed.namespace_id
        return out

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Dropbox OAuth 2.0 endpoints + pinned host set (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://www.dropbox.com/oauth2/authorize",
            token_url="https://api.dropboxapi.com/oauth2/token",
            scopes=(
                "account_info.read",
                "files.metadata.read",
                "files.content.read",
                "sharing.read",
            ),
            client_id=get_settings().dropbox_oauth_client_id,
            client_secret=get_settings().dropbox_oauth_client_secret,
            allowed_hosts=(
                "www.dropbox.com",
                "api.dropboxapi.com",
                "content.dropboxapi.com",
            ),
            extra_authorize_params={"token_access_type": "offline"},
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange Dropbox identity probe (``users/get_current_account``)."""
        return await api.fetch_account_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed shared-folder / file member and owner allow-list."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe (``users/get_current_account``); never raises."""
        try:
            email = await api.fetch_account_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of the configured Dropbox path (ADR-0019 §3).

        Captures the baseline cursor via ``files/list_folder/get_latest_cursor``
        **before** enumeration begins so the first incremental replay covers the
        entire enumeration window.
        """
        from app.core.config import get_settings

        cap = get_settings().dropbox_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = run.acl_context
        cache = _RunCache()

        # 1. Capture baseline cursor BEFORE enumeration begins (ADR-0019 §3).
        baseline_dropbox_cursor = await api.get_latest_cursor(
            run.http, path=cfg.path, namespace_id=cfg.namespace_id
        )

        # 2. Enumerate entries under the configured path/namespace.
        entries, _ = await api.list_folder(run.http, path=cfg.path, namespace_id=cfg.namespace_id)

        shared_folder_paths: dict[str, str] = {}
        path_to_sf_id: dict[str, str] = {}
        for entry in entries:
            if entry.get(".tag") != "folder":
                continue
            sharing = entry.get("sharing_info")
            path_lower = entry.get("path_lower")
            if isinstance(sharing, Mapping) and isinstance(path_lower, str) and path_lower:
                sf_id = sharing.get("shared_folder_id")
                if isinstance(sf_id, str) and sf_id:
                    shared_folder_paths[sf_id] = path_lower
                    path_to_sf_id[path_lower] = sf_id

        docs: list[FetchedDoc] = []
        skipped = 0

        for entry in entries:
            if entry.get(".tag") != "file":
                continue
            try:
                doc = await cls._build_file_doc(
                    run.http,
                    entry,
                    cfg=cfg,
                    ctx=ctx,
                    cap=cap,
                    cache=cache,
                    path_to_sf_id=path_to_sf_id,
                    shared_folder_paths=shared_folder_paths,
                )
            except _AclUnavailable:
                skipped += 1
                continue
            if doc is None:
                skipped += 1
                continue
            docs.append(doc)

        # Snapshot member hashes for any discovered shared folders not yet fetched.
        if cfg.include_shared_folders:
            for sf_id in list(shared_folder_paths):
                if sf_id not in cache.folder_hashes:
                    try:
                        await cls._get_folder_members(run.http, sf_id, cache=cache)
                    except _AclUnavailable:
                        get_logger(__name__).warning(
                            "dropbox.shared_folder_acl_unavailable",
                            shared_folder_id=sf_id,
                        )

        baseline_cursor = _encode_cursor(
            dropbox_cursor=baseline_dropbox_cursor,
            shared_folder_hashes=cache.folder_hashes,
            shared_folder_paths=shared_folder_paths,
        )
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
        """Incremental ``files/list_folder/continue`` replay (ADR-0019 §3).

        Yields one :class:`SyncPage` per Dropbox cursor page so the framework
        commits mutations, ``stale_scope_ids`` stamps, and ``next_cursor``
        atomically. Handles:

        * Dropbox ``reset`` (HTTP 409) / HTTP 410 / malformed cursor →
          :class:`CursorExpiredError` before any page is yielded;
        * ``.tag == "deleted"`` entries → ``deleted_external_ids`` + folder path
          ``stale_scope_ids``;
        * shared-folder updates & silent membership changes → ``stale_scope_ids``
          (``shared_folder:<id>``) + budget-bounded descendant re-examination;
        * missing metadata, unreadable ACLs, descendant enumeration failure, or
          budget exhaustion → ``PageIntegrity.INCOMPLETE`` (fail closed).
        """
        from app.core.config import get_settings

        cap = get_settings().dropbox_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = run.acl_context
        dropbox_cursor, sf_hashes, sf_paths = _decode_cursor(cursor)
        cache = _RunCache()
        refetch_budget = _CASCADE_REFETCH_BUDGET

        path_to_sf_id: dict[str, str] = {path: sf_id for sf_id, path in sf_paths.items()}

        for _ in range(api._MAX_PAGINATION_PAGES):
            payload = await api.list_folder_continue_page(
                run.http,
                cursor=dropbox_cursor,
                namespace_id=cfg.namespace_id,
            )
            raw_entries = payload.get("entries")
            entries = raw_entries if isinstance(raw_entries, list) else None
            has_more = bool(payload.get("has_more"))
            next_dropbox_cursor = str(payload["cursor"])

            upserts: list[FetchedDoc] = []
            upserted_ids: set[str] = set()
            deleted: set[str] = set()
            stale_scopes: set[str] = set()
            changed_sf_ids: set[str] = set()
            incomplete = False

            if entries is None:
                incomplete = True
            else:
                for entry in entries:
                    if not isinstance(entry, dict):
                        incomplete = True
                        continue
                    tag = entry.get(".tag")
                    if tag == "deleted":
                        path_lower = entry.get("path_lower")
                        if isinstance(path_lower, str) and path_lower:
                            deleted.add(_doc_external_id(path_lower, namespace_id=cfg.namespace_id))
                            stale_scopes.add(f"path:{path_lower}")
                            removed_sf_id = path_to_sf_id.pop(path_lower, None)
                            if removed_sf_id is not None:
                                stale_scopes.add(f"shared_folder:{removed_sf_id}")
                                sf_paths.pop(removed_sf_id, None)
                                sf_hashes.pop(removed_sf_id, None)
                        else:
                            entry_id = entry.get("id")
                            if isinstance(entry_id, str) and entry_id:
                                deleted.add(entry_id)
                            else:
                                incomplete = True
                        continue

                    if tag == "folder":
                        path_lower = entry.get("path_lower")
                        sharing = entry.get("sharing_info")
                        if (
                            isinstance(sharing, Mapping)
                            and isinstance(path_lower, str)
                            and path_lower
                        ):
                            sf_id = sharing.get("shared_folder_id")
                            if isinstance(sf_id, str) and sf_id and cfg.include_shared_folders:
                                sf_paths[sf_id] = path_lower
                                path_to_sf_id[path_lower] = sf_id
                                stale_scopes.add(f"shared_folder:{sf_id}")
                                stale_scopes.add(f"path:{path_lower}")
                                changed_sf_ids.add(sf_id)
                        elif not isinstance(path_lower, str) or not path_lower:
                            incomplete = True
                        continue

                    if tag == "file":
                        path_lower = entry.get("path_lower")
                        name = entry.get("name")
                        if (
                            not isinstance(path_lower, str)
                            or not path_lower
                            or not isinstance(name, str)
                            or not name
                        ):
                            incomplete = True
                            continue
                        sharing = entry.get("sharing_info")
                        if isinstance(sharing, Mapping) and (
                            sharing.get("no_access") is True or sharing.get("traverse_only") is True
                        ):
                            deleted.add(_doc_external_id(path_lower, namespace_id=cfg.namespace_id))
                            continue
                        try:
                            doc = await cls._build_file_doc(
                                run.http,
                                entry,
                                cfg=cfg,
                                ctx=ctx,
                                cap=cap,
                                cache=cache,
                                path_to_sf_id=path_to_sf_id,
                                shared_folder_paths=sf_paths,
                            )
                        except _AclUnavailable:
                            incomplete = True
                            continue
                        if doc is not None:
                            upserts.append(doc)
                            if doc.external_id is not None:
                                upserted_ids.add(doc.external_id)
                        continue

                    # Unknown or absent entry tag ⇒ cannot prove effect (fail closed).
                    incomplete = True

            # Check shared-folder membership cascades: always check folders changed
            # on this page, and on the terminal page inspect all tracked shared
            # folders so silent membership changes trigger immediate cascades.
            folders_to_check = set(changed_sf_ids)
            if not has_more and cfg.include_shared_folders:
                folders_to_check.update(sf_paths.keys())

            for sf_id in sorted(folders_to_check):
                sf_path = sf_paths.get(sf_id)
                if sf_path is None:
                    stale_scopes.add(f"shared_folder:{sf_id}")
                    incomplete = True
                    continue
                try:
                    # Force a fresh membership read on cascade check.
                    cache.folder_members.pop(sf_id, None)
                    cache.folder_hashes.pop(sf_id, None)
                    await cls._get_folder_members(run.http, sf_id, cache=cache)
                except _AclUnavailable:
                    stale_scopes.add(f"shared_folder:{sf_id}")
                    incomplete = True
                    continue

                live_hash = cache.folder_hashes[sf_id]
                previous_hash = sf_hashes.get(sf_id)
                membership_changed = sf_id in changed_sf_ids or live_hash != previous_hash
                if not membership_changed:
                    continue

                stale_scopes.add(f"shared_folder:{sf_id}")
                stale_scopes.add(f"path:{sf_path}")
                refetched, used, complete = await cls._cascade_refetch_folder(
                    run.http,
                    sf_id=sf_id,
                    sf_path=sf_path,
                    cfg=cfg,
                    ctx=ctx,
                    cap=cap,
                    cache=cache,
                    path_to_sf_id=path_to_sf_id,
                    shared_folder_paths=sf_paths,
                    already_emitted=upserted_ids,
                    budget=refetch_budget,
                )
                refetch_budget -= used
                upserts.extend(refetched)
                for doc in refetched:
                    if doc.external_id is not None:
                        upserted_ids.add(doc.external_id)
                if complete:
                    sf_hashes[sf_id] = live_hash
                else:
                    incomplete = True

            # Persist newly discovered folder hashes that didn't trigger incomplete cascades.
            for sf_id, digest in cache.folder_hashes.items():
                if sf_id not in sf_hashes and not incomplete:
                    sf_hashes[sf_id] = digest

            dropbox_cursor = next_dropbox_cursor
            next_cursor = _encode_cursor(
                dropbox_cursor=dropbox_cursor,
                shared_folder_hashes=sf_hashes,
                shared_folder_paths=sf_paths,
            )
            yield SyncPage(
                upserts=tuple(upserts),
                deleted_external_ids=frozenset(deleted),
                next_cursor=next_cursor,
                stale_scope_ids=frozenset(stale_scopes),
                integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
            )
            if not has_more:
                return

        raise ConnectorError(
            "dropbox list_folder/continue pagination exceeded safety limit",
            code="dropbox_api_error",
        )

    # --- helpers -------------------------------------------------------------

    @classmethod
    async def _get_owner_email(cls, http: httpx.AsyncClient, *, cache: _RunCache) -> str | None:
        if "email" in cache.owner:
            return cache.owner["email"]
        for _ in range(_ACL_FETCH_ATTEMPTS):
            try:
                email = await api.fetch_account_email(http)
                cache.owner["email"] = email
                return email
            except ConnectorError:
                continue
        raise _AclUnavailable("unable to fetch dropbox account owner email")

    @classmethod
    async def _get_folder_members(
        cls,
        http: httpx.AsyncClient,
        shared_folder_id: str,
        *,
        cache: _RunCache,
    ) -> list[dict[str, object]]:
        cached = cache.folder_members.get(shared_folder_id)
        if cached is not None:
            return cached
        for _ in range(_ACL_FETCH_ATTEMPTS):
            try:
                raw_members = await api.list_folder_members(http, shared_folder_id=shared_folder_id)
            except ConnectorError:
                continue
            normalized = api.normalize_member_permissions(raw_members)
            cache.folder_members[shared_folder_id] = normalized
            cache.folder_hashes[shared_folder_id] = _hash_permissions(normalized)
            return normalized
        raise _AclUnavailable(f"unable to list members for shared folder {shared_folder_id}")

    @classmethod
    async def _get_file_members(
        cls,
        http: httpx.AsyncClient,
        file_id: str,
    ) -> list[dict[str, object]]:
        for _ in range(_ACL_FETCH_ATTEMPTS):
            try:
                raw_members = await api.list_file_members(http, file_id=file_id)
            except ConnectorError:
                continue
            return api.normalize_member_permissions(raw_members)
        raise _AclUnavailable(f"unable to list members for shared file {file_id}")

    @classmethod
    async def _resolve_file_acl(
        cls,
        http: httpx.AsyncClient,
        entry: Mapping[str, Any],
        *,
        ctx: AclMappingContext | None,
        cache: _RunCache,
        shared_folder_id: str | None,
        path_lower: str,
    ) -> SourceAcl:
        """Build the file's mirrored :class:`SourceAcl` (fail closed on error)."""
        scopes: set[str] = set(_ancestor_path_scopes(path_lower))
        if shared_folder_id:
            scopes.add(f"shared_folder:{shared_folder_id}")

        sharing = entry.get("sharing_info")
        no_access = isinstance(sharing, Mapping) and sharing.get("no_access") is True
        traverse_only = isinstance(sharing, Mapping) and sharing.get("traverse_only") is True
        if no_access or traverse_only:
            return SourceAcl(principals=frozenset(), scope_ids=frozenset(scopes))

        permissions: list[dict[str, object]] = []
        has_explicit = entry.get("has_explicit_shared_members") is True

        if shared_folder_id:
            permissions.extend(await cls._get_folder_members(http, shared_folder_id, cache=cache))
            if has_explicit:
                file_ref = entry.get("id") or path_lower
                if isinstance(file_ref, str) and file_ref:
                    permissions.extend(await cls._get_file_members(http, file_ref))
        elif has_explicit:
            file_ref = entry.get("id") or path_lower
            if not isinstance(file_ref, str) or not file_ref:
                raise _AclUnavailable("shared file missing identifier")
            permissions.extend(await cls._get_file_members(http, file_ref))
        else:
            owner_email = await cls._get_owner_email(http, cache=cache)
            if owner_email is not None:
                permissions.append(
                    {
                        "type": "user",
                        "role": "owner",
                        "email": owner_email,
                        "inherited": False,
                    }
                )

        if ctx is None:
            return SourceAcl(principals=frozenset(), scope_ids=frozenset(scopes))

        raw_acl: dict[str, object] = {"permissions": permissions}
        principals = cls.map_acl(raw_acl, ctx)
        return SourceAcl(principals=principals, scope_ids=frozenset(scopes))

    @classmethod
    async def _build_file_doc(
        cls,
        http: httpx.AsyncClient,
        entry: Mapping[str, Any],
        *,
        cfg: _DropboxConfig,
        ctx: AclMappingContext | None,
        cap: int,
        cache: _RunCache,
        path_to_sf_id: Mapping[str, str],
        shared_folder_paths: dict[str, str],
    ) -> FetchedDoc | None:
        """Build one :class:`FetchedDoc` from a Dropbox ``file`` entry, or ``None`` if skipped."""
        path_lower = entry.get("path_lower")
        name = entry.get("name")
        if (
            not isinstance(path_lower, str)
            or not path_lower
            or not isinstance(name, str)
            or not name
        ):
            return None

        sharing = entry.get("sharing_info")
        if isinstance(sharing, Mapping) and (
            sharing.get("no_access") is True or sharing.get("traverse_only") is True
        ):
            return None

        sf_id = _shared_folder_id_for_entry(entry, path_to_sf_id=path_to_sf_id)
        if sf_id and not cfg.include_shared_folders:
            return None
        if sf_id and sf_id not in shared_folder_paths:
            parent_dir = posixpath.dirname(path_lower)
            if parent_dir and parent_dir != "/":
                shared_folder_paths[sf_id] = parent_dir

        is_paper = _is_paper_doc(entry)
        ext = _file_extension(entry)
        if is_paper:
            if not cfg.include_paper:
                return None
            export_fmt = _paper_export_format(entry)
            if export_fmt is None:
                return None
        elif (
            ext not in _TEXT_EXTENSIONS
            and ext not in _HTML_EXTENSIONS
            and ext not in _BINARY_EXTENSIONS
        ):
            return None

        # Pre-check declared size before downloading (still enforced while streaming).
        declared_size = entry.get("size")
        if isinstance(declared_size, int) and declared_size > cap:
            get_logger(__name__).info("dropbox.skip_oversize", path=path_lower, size=declared_size)
            return None

        # Resolve ACL BEFORE downloading content (fail closed on ACL error).
        acl = await cls._resolve_file_acl(
            http,
            entry,
            ctx=ctx,
            cache=cache,
            shared_folder_id=sf_id,
            path_lower=path_lower,
        )

        file_ref = entry.get("id")
        target = file_ref if isinstance(file_ref, str) and file_ref else path_lower

        if is_paper:
            export_fmt = _paper_export_format(entry)
            assert export_fmt is not None
            raw_bytes = await api.export_file(
                http,
                file_path_or_id=target,
                export_format=export_fmt,
                max_bytes=cap,
                namespace_id=cfg.namespace_id,
            )
            if raw_bytes is None:
                get_logger(__name__).info("dropbox.skip_oversize_export", path=path_lower)
                return None
            decoded = raw_bytes.decode("utf-8", errors="replace")
            text = _extract_html_text(decoded) if export_fmt == "html" else decoded.strip()
            mime_type = "text/markdown" if export_fmt == "markdown" else "text/plain"
            data: bytes | None = None
        else:
            raw_bytes = await api.download_file(
                http,
                file_path_or_id=target,
                max_bytes=cap,
                namespace_id=cfg.namespace_id,
            )
            if raw_bytes is None:
                get_logger(__name__).info("dropbox.skip_oversize_download", path=path_lower)
                return None
            if ext in _BINARY_EXTENSIONS:
                text = ""
                data = raw_bytes
                mime_type = _BINARY_EXTENSIONS[ext]
            elif ext in _HTML_EXTENSIONS:
                text = _extract_html_text(raw_bytes.decode("utf-8", errors="replace"))
                data = None
                mime_type = "text/plain"
            else:
                text = raw_bytes.decode("utf-8", errors="replace").strip()
                data = None
                mime_type = _TEXT_EXTENSIONS[ext]

        modified_at = _parse_iso_utc(entry.get("server_modified")) or _parse_iso_utc(
            entry.get("client_modified")
        )
        return FetchedDoc(
            title=name,
            text=text,
            url=_file_deep_link(entry),
            external_id=_doc_external_id(path_lower, namespace_id=cfg.namespace_id),
            modified_at=modified_at,
            acl=acl,
            data=data,
            mime_type=mime_type,
        )

    @classmethod
    async def _cascade_refetch_folder(
        cls,
        http: httpx.AsyncClient,
        *,
        sf_id: str,
        sf_path: str,
        cfg: _DropboxConfig,
        ctx: AclMappingContext | None,
        cap: int,
        cache: _RunCache,
        path_to_sf_id: Mapping[str, str],
        shared_folder_paths: dict[str, str],
        already_emitted: set[str],
        budget: int,
    ) -> tuple[list[FetchedDoc], int, bool]:
        """Re-enumerate and re-emit files under a changed shared folder within ``budget``."""
        try:
            entries, _ = await api.list_folder(http, path=sf_path, namespace_id=cfg.namespace_id)
        except ConnectorError:
            return [], 0, False

        docs: list[FetchedDoc] = []
        used = 0
        complete = True

        for entry in entries:
            if entry.get(".tag") != "file":
                continue
            path_lower = entry.get("path_lower")
            if not isinstance(path_lower, str) or not path_lower:
                complete = False
                continue
            ext_id = _doc_external_id(path_lower, namespace_id=cfg.namespace_id)
            if ext_id in already_emitted:
                continue
            if used >= budget:
                complete = False
                break
            # Ensure the file resolves against the cascaded shared folder id.
            enriched = dict(entry)
            sharing = (
                dict(enriched["sharing_info"])
                if isinstance(enriched.get("sharing_info"), Mapping)
                else {}
            )
            if not sharing.get("parent_shared_folder_id"):
                sharing["parent_shared_folder_id"] = sf_id
            enriched["sharing_info"] = sharing
            try:
                doc = await cls._build_file_doc(
                    http,
                    enriched,
                    cfg=cfg,
                    ctx=ctx,
                    cap=cap,
                    cache=cache,
                    path_to_sf_id=path_to_sf_id,
                    shared_folder_paths=shared_folder_paths,
                )
            except _AclUnavailable:
                complete = False
                continue
            used += 1
            if doc is not None:
                docs.append(doc)

        return docs, used, complete


__all__ = ("DropboxConnector",)
