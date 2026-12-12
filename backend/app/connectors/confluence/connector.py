"""The Confluence Cloud connector — read-only sync, ACL mirroring & incremental CQL sync.

Issue #1127, ADR-0019 §2/§3/§5. The single module boundary that talks to
Atlassian Confluence Cloud (ADR-0004): plain httpx against Confluence Cloud REST
API over the framework's guarded, authenticated ``run.http`` — no vendor SDK, no
vault/DB/config-secret access from connector code (ADR-0019 §4 prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Atlassian OAuth 2.0 (3LO) endpoints + pinned host set
  (``auth.atlassian.com``, ``api.atlassian.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe (``GET /me``);
* ``sync(source, run)`` — full read-only enumeration of configured spaces
  (pages, comments, supported attachments), baseline CQL cursor captured
  **before** enumeration begins;
* ``fetch_changes(source, cursor, run)`` — incremental per-space CQL
  ``lastModified`` replay yielding atomic :class:`SyncPage` batches, handling
  archived/trashed deletions, parent-page/space restriction cascades
  (``stale_scope_ids`` + budget-bounded descendant re-examination), and
  fail-closed ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed intersection of space read
  permissions and explicit/inherited page read restrictions
  (:mod:`app.connectors.confluence.acl`).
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
from app.connectors.confluence import api
from app.connectors.confluence.acl import map_acl as _map_acl_impl
from app.connectors.oauth import OAuthSpec
from app.core.logging import get_logger
from app.domain.entities import Source

# Validation patterns preventing path traversal and CQL injection.
_CLOUD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SPACE_KEY_RE = re.compile(r"^[A-Za-z0-9_~-]{1,255}$")

# Whitespace normalization for extracted storage XHTML.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Supported attachment MIME types passed through to Lumen's ingestion pipeline.
_PASSTHROUGH_MIMES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "text/plain",
        "text/markdown",
    }
)

# Content statuses representing removed/deleted pages in incremental search.
_DELETED_STATUSES = frozenset({"trashed", "archived", "deleted"})

# Tags whose contents are never readable prose in Confluence storage XHTML.
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "ac:parameter"})

_HEADING_LEVELS = MappingProxyType({"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6})

_BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "br",
        "section",
        "article",
        "blockquote",
        "pre",
        "ac:plain-text-body",
        "ac:rich-text-body",
        "ac:structured-macro",
    }
)

# Bounded restriction-fetch retries per page/ancestor (ADR-0019 §2 fail closed).
_ACL_FETCH_ATTEMPTS = 2

# Cascade re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Cursor schema version.
_CURSOR_VERSION = 1

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "cloud_id",
        "space_keys",
        "site_url",
        "include_attachments",
        "include_comments",
        "collection_id",
    }
)


class _AclUnavailable(Exception):
    """A page or ancestor's read restrictions could not be fetched (fail closed)."""


@dataclass(frozen=True, slots=True)
class _ConfluenceConfig:
    """Validated Confluence Cloud source configuration."""

    cloud_id: str
    space_keys: tuple[str, ...]
    site_url: str | None
    include_attachments: bool
    include_comments: bool


@dataclass(slots=True)
class _RunCache:
    """Per-run memo of fetched read-restriction layers to avoid redundant calls."""

    restrictions: dict[str, dict[str, Any] | None] = field(default_factory=dict)


class _StorageXhtmlExtractor(HTMLParser):
    """Extract clean structured text with headings, lists, tables, and code macros.

    Call-local instance (P3 compliant). Drops ``<ac:parameter>`` and non-content
    tags while preserving section headings (``# .. ######``), list items, table
    cells, and CDATA code blocks inside ``<ac:plain-text-body>``.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0
        self._in_cell = False
        self._row_cells: list[str] = []
        self._current_cell: list[str] = []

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
        if lower == "tr":
            self._row_cells = []
            return
        if lower in {"td", "th"}:
            self._in_cell = True
            self._current_cell = []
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
        if lower in {"td", "th"}:
            if self._in_cell:
                cell_text = _normalize_ws("".join(self._current_cell))
                self._row_cells.append(cell_text)
                self._current_cell = []
                self._in_cell = False
            return
        if lower == "tr":
            if self._row_cells:
                self._parts.append("\n" + " | ".join(self._row_cells) + "\n")
                self._row_cells = []
            return
        if lower in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_cell:
            self._current_cell.append(data)
        else:
            self._parts.append(data)

    def unknown_decl(self, data: str) -> None:
        """Preserve CDATA payloads used by Confluence code/noformat macros."""
        if self._skip_depth > 0:
            return
        if data.startswith("CDATA["):
            payload = data[6:]
            if self._in_cell:
                self._current_cell.append(payload)
            else:
                self._parts.append(payload)

    def text(self) -> str:
        return "".join(self._parts)


def _normalize_ws(text: str) -> str:
    collapsed = _WS_RUN.sub(" ", text)
    collapsed = _BLANK_LINES.sub("\n\n", collapsed)
    return "\n".join(line.strip() for line in collapsed.splitlines()).strip()


def extract_storage_xhtml(xhtml: str) -> str:
    """Convert Confluence storage-format XHTML into clean structured plain text."""
    if not xhtml:
        return ""
    parser = _StorageXhtmlExtractor()
    parser.feed(xhtml)
    parser.close()
    return _normalize_ws(parser.text())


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


def _parse_config(config: Mapping[str, object]) -> _ConfluenceConfig:
    """Validate and parse Confluence connector config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown confluence config keys: {', '.join(unknown)}")

    cloud_id = config.get("cloud_id")
    if not isinstance(cloud_id, str) or not _CLOUD_ID_RE.match(cloud_id):
        raise ConnectorConfigError(
            "cloud_id must be a non-empty alphanumeric/hyphen/underscore identifier"
        )

    raw_spaces = config.get("space_keys")
    if not isinstance(raw_spaces, list) or not raw_spaces:
        raise ConnectorConfigError("space_keys must be a non-empty list of space keys")

    seen: set[str] = set()
    normalized_spaces: list[str] = []
    for item in raw_spaces:
        if not isinstance(item, str):
            raise ConnectorConfigError("each space_keys entry must be a string")
        key = item.strip()
        if not _SPACE_KEY_RE.match(key):
            raise ConnectorConfigError(f"invalid confluence space key {item!r}")
        if key not in seen:
            seen.add(key)
            normalized_spaces.append(key)

    site_url_raw = config.get("site_url")
    site_url = _validate_site_url(site_url_raw) if site_url_raw is not None else None

    include_attachments = config.get("include_attachments", True)
    if not isinstance(include_attachments, bool):
        raise ConnectorConfigError("include_attachments must be a boolean")

    include_comments = config.get("include_comments", True)
    if not isinstance(include_comments, bool):
        raise ConnectorConfigError("include_comments must be a boolean")

    return _ConfluenceConfig(
        cloud_id=cloud_id,
        space_keys=tuple(normalized_spaces),
        site_url=site_url,
        include_attachments=include_attachments,
        include_comments=include_comments,
    )


def _format_iso_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def _format_cql_timestamp(iso_ts: str) -> str:
    """Format an ISO-8601 UTC timestamp for Confluence CQL ``lastModified``."""
    parsed = _parse_iso_utc(iso_ts)
    if parsed is None:
        raise CursorExpiredError("confluence cursor timestamp is unparseable")
    return parsed.strftime("%Y-%m-%d %H:%M")


def _encode_cursor(space_cursors: Mapping[str, str]) -> str:
    ordered = {key: space_cursors[key] for key in sorted(space_cursors)}
    return json.dumps(
        {"v": _CURSOR_VERSION, "spaces": ordered},
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(cursor: str, *, expected_spaces: tuple[str, ...]) -> dict[str, str]:
    """Decode and validate a per-space cursor; raises CursorExpiredError on mismatch."""
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("confluence cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("confluence cursor version mismatch")
    spaces = parsed.get("spaces")
    if not isinstance(spaces, dict):
        raise CursorExpiredError("confluence cursor missing space map")

    decoded: dict[str, str] = {}
    for space_key in expected_spaces:
        raw_ts = spaces.get(space_key)
        if not isinstance(raw_ts, str) or _parse_iso_utc(raw_ts) is None:
            raise CursorExpiredError(
                f"confluence cursor missing valid timestamp for space {space_key!r}"
            )
        decoded[space_key] = raw_ts
    return decoded


def _page_deep_link(
    page: Mapping[str, Any],
    *,
    cfg: _ConfluenceConfig,
    space: Mapping[str, Any],
    space_key: str,
    page_id: str,
) -> str:
    """Construct the canonical clickable Confluence page deep link."""
    links = page.get("_links")
    webui = links.get("webui") if isinstance(links, Mapping) else None
    space_links = space.get("_links")
    api_base_link = (
        links.get("base")
        if isinstance(links, Mapping) and isinstance(links.get("base"), str)
        else space_links.get("base")
        if isinstance(space_links, Mapping) and isinstance(space_links.get("base"), str)
        else None
    )
    base_url = cfg.site_url
    if base_url is None and isinstance(api_base_link, str) and api_base_link.startswith("https://"):
        base_url = api_base_link.rstrip("/")

    if isinstance(webui, str) and webui.startswith("/") and base_url is not None:
        return f"{base_url}{webui}"
    if base_url is not None:
        return f"{base_url}/spaces/{quote(space_key, safe='')}/pages/{quote(page_id, safe='')}"
    return (
        f"https://api.atlassian.com/ex/confluence/{quote(cfg.cloud_id, safe='')}"
        f"/wiki/spaces/{quote(space_key, safe='')}/pages/{quote(page_id, safe='')}"
    )


def _attachment_deep_link(
    attachment: Mapping[str, Any],
    *,
    page_url: str,
    cfg: _ConfluenceConfig,
    space: Mapping[str, Any],
    attachment_id: str,
) -> str:
    links = attachment.get("_links")
    webui = links.get("webui") if isinstance(links, Mapping) else None
    space_links = space.get("_links")
    api_base_link = (
        space_links.get("base")
        if isinstance(space_links, Mapping) and isinstance(space_links.get("base"), str)
        else None
    )
    base_url = cfg.site_url
    if base_url is None and isinstance(api_base_link, str) and api_base_link.startswith("https://"):
        base_url = api_base_link.rstrip("/")
    if isinstance(webui, str) and webui.startswith("/") and base_url is not None:
        return f"{base_url}{webui}"
    return f"{page_url}#attachment-{quote(attachment_id, safe='')}"


def _extract_ancestors(page: Mapping[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return ``(ancestor_ids, ancestor_titles)`` in root-to-parent order."""
    raw_ancestors = page.get("ancestors")
    if not isinstance(raw_ancestors, list):
        return (), ()
    ids: list[str] = []
    titles: list[str] = []
    for ancestor in raw_ancestors:
        if not isinstance(ancestor, Mapping):
            continue
        anc_id = ancestor.get("id")
        if isinstance(anc_id, str) and anc_id:
            ids.append(anc_id)
            anc_title = ancestor.get("title")
            titles.append(anc_title if isinstance(anc_title, str) and anc_title else anc_id)
    return tuple(ids), tuple(titles)


def _page_modified_at(page: Mapping[str, Any]) -> datetime | None:
    version = page.get("version")
    if isinstance(version, Mapping):
        return _parse_iso_utc(version.get("when"))
    return None


def _page_storage_value(page: Mapping[str, Any]) -> str:
    body = page.get("body")
    if not isinstance(body, Mapping):
        return ""
    storage = body.get("storage")
    if not isinstance(storage, Mapping):
        return ""
    value = storage.get("value")
    return value if isinstance(value, str) else ""


def _attachment_mime_and_size(attachment: Mapping[str, Any]) -> tuple[str | None, int | None]:
    metadata = attachment.get("metadata")
    extensions = attachment.get("extensions")
    mime: object = None
    size: object = None
    if isinstance(metadata, Mapping):
        mime = metadata.get("mediaType")
    if not isinstance(mime, str) and isinstance(extensions, Mapping):
        mime = extensions.get("mediaType")
    if isinstance(extensions, Mapping):
        size = extensions.get("fileSize")
    resolved_mime = (
        mime.split(";", 1)[0].strip().lower() if isinstance(mime, str) and mime else None
    )
    resolved_size = size if isinstance(size, int) and size >= 0 else None
    return resolved_mime, resolved_size


@dataclass(frozen=True, eq=False, repr=False)
class ConfluenceConnector:
    """Managed read-only Confluence Cloud connector (ADR-0019, Issue #1127)."""

    name = "confluence"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise Confluence Cloud source config (INV-8)."""
        parsed = _parse_config(config)
        out: dict[str, object] = {
            "cloud_id": parsed.cloud_id,
            "space_keys": list(parsed.space_keys),
            "include_attachments": parsed.include_attachments,
            "include_comments": parsed.include_comments,
        }
        if parsed.site_url is not None:
            out["site_url"] = parsed.site_url
        return out

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Atlassian OAuth 2.0 (3LO) endpoints + pinned host set (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://auth.atlassian.com/authorize",
            token_url="https://auth.atlassian.com/oauth/token",
            scopes=(
                "read:confluence-space.summary",
                "read:confluence-content.all",
                "read:confluence-content.permission",
                "read:confluence-props",
                "search:confluence",
                "read:me",
                "offline_access",
            ),
            client_id=get_settings().confluence_oauth_client_id,
            client_secret=get_settings().confluence_oauth_client_secret,
            allowed_hosts=("auth.atlassian.com", "api.atlassian.com"),
            extra_authorize_params={
                "audience": "api.atlassian.com",
                "prompt": "consent",
            },
            token_request_format="json",
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange Atlassian identity probe (``GET /me``)."""
        return await api.fetch_me_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed space + page/ancestor restriction intersection."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe (``GET /me``); reports faults, never raises."""
        try:
            email = await api.fetch_me_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of configured spaces (ADR-0019 §3 bootstrap).

        Captures the per-space baseline cursor **before** enumeration begins so
        the first incremental CQL replay covers the enumeration window.
        """
        from app.core.config import get_settings

        cap = get_settings().confluence_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = run.acl_context
        cache = _RunCache()

        # 1. Capture baseline timestamp BEFORE enumeration begins.
        baseline_ts = _format_iso_utc(datetime.now(UTC))
        baseline_cursor = _encode_cursor({sk: baseline_ts for sk in cfg.space_keys})

        docs: list[FetchedDoc] = []
        skipped = 0

        # 2. Enumerate each configured space.
        for space_key in cfg.space_keys:
            space = await api.get_space(run.http, cloud_id=cfg.cloud_id, space_key=space_key)
            space_perms = api.normalize_space_permissions(space.get("permissions"))
            pages = await api.list_space_pages(run.http, cloud_id=cfg.cloud_id, space_key=space_key)
            for page in pages:
                try:
                    page_docs, page_skipped = await cls._build_page_docs(
                        run.http,
                        page,
                        cfg=cfg,
                        space=space,
                        space_key=space_key,
                        space_perms=space_perms,
                        ctx=ctx,
                        cap=cap,
                        cache=cache,
                    )
                except _AclUnavailable:
                    skipped += 1
                    continue
                docs.extend(page_docs)
                skipped += page_skipped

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
        """Incremental CQL ``lastModified`` replay per configured space (ADR-0019 §3).

        Yields one :class:`SyncPage` per CQL result page so the framework can
        commit mutations, ``stale_scope_ids`` stamps, and ``next_cursor``
        atomically. Handles:

        * archived/trashed/deleted pages → ``deleted_external_ids`` + stale scope;
        * parent-page updates with descendants or space-level permission changes
          → ``stale_scope_ids`` + budget-bounded descendant re-examination;
        * missing metadata, descendant enumeration failure, budget exhaustion,
          or unreadable ACLs → ``PageIntegrity.INCOMPLETE`` (fail closed);
        * invalid/missing/HTTP-410 cursor → :class:`CursorExpiredError` before
          any page is yielded.
        """
        from app.core.config import get_settings

        cap = get_settings().confluence_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = run.acl_context
        space_cursors = _decode_cursor(cursor, expected_spaces=cfg.space_keys)
        cache = _RunCache()
        refetch_budget = _CASCADE_REFETCH_BUDGET

        for space_key in cfg.space_keys:
            space = await api.get_space(run.http, cloud_id=cfg.cloud_id, space_key=space_key)
            space_perms = api.normalize_space_permissions(space.get("permissions"))
            cql_since = _format_cql_timestamp(space_cursors[space_key])
            cql = (
                f'space = "{space_key}" AND type = page '
                f'AND lastModified >= "{cql_since}" ORDER BY lastModified ASC'
            )

            start = 0
            space_high_water = space_cursors[space_key]
            for _ in range(api._MAX_PAGINATION_PAGES):
                payload = await api.search_cql_page(
                    run.http, cloud_id=cfg.cloud_id, cql=cql, start=start
                )
                raw_results = payload.get("results")
                results = raw_results if isinstance(raw_results, list) else []

                upserts: list[FetchedDoc] = []
                upserted_ids: set[str] = set()
                deleted: set[str] = set()
                stale_scopes: set[str] = set()
                cascade_pages: list[dict[str, Any]] = []
                refetch_whole_space = False
                incomplete = False

                for item in results:
                    if not isinstance(item, dict):
                        incomplete = True
                        continue

                    item_type = item.get("type")
                    if item_type == "space":
                        stale_scopes.add(f"space:{space_key}")
                        refetch_whole_space = True
                        continue

                    page_id = item.get("id")
                    if not isinstance(page_id, str) or not page_id:
                        incomplete = True
                        continue

                    mod_dt = _page_modified_at(item)
                    if mod_dt is not None:
                        mod_iso = _format_iso_utc(mod_dt)
                        if mod_iso > space_high_water:
                            space_high_water = mod_iso

                    status = item.get("status")
                    if item.get("removed") is True or (
                        isinstance(status, str) and status in _DELETED_STATUSES
                    ):
                        deleted.add(f"page:{page_id}")
                        stale_scopes.add(f"page:{page_id}")
                        continue

                    # Live change with no body/version/title metadata ⇒ unprovable.
                    if (
                        item.get("body") is None
                        and item.get("version") is None
                        and item.get("title") is None
                    ):
                        incomplete = True
                        continue

                    try:
                        page_docs, _ = await cls._build_page_docs(
                            run.http,
                            item,
                            cfg=cfg,
                            space=space,
                            space_key=space_key,
                            space_perms=space_perms,
                            ctx=ctx,
                            cap=cap,
                            cache=cache,
                        )
                    except _AclUnavailable:
                        incomplete = True
                        continue

                    for doc in page_docs:
                        if doc.external_id is not None:
                            upserted_ids.add(doc.external_id)
                        upserts.append(doc)

                    # Parent-page restriction cascade check: Confluence does not
                    # bump lastModified on descendants when a parent page's read
                    # restrictions change.
                    try:
                        descendants = await api.list_descendant_pages(
                            run.http, cloud_id=cfg.cloud_id, page_id=page_id
                        )
                    except ConnectorError:
                        stale_scopes.add(f"page:{page_id}")
                        incomplete = True
                        continue
                    if descendants:
                        stale_scopes.add(f"page:{page_id}")
                        cascade_pages.extend(descendants)

                if refetch_whole_space:
                    try:
                        space_pages = await api.list_space_pages(
                            run.http, cloud_id=cfg.cloud_id, space_key=space_key
                        )
                    except ConnectorError:
                        incomplete = True
                    else:
                        cascade_pages.extend(space_pages)

                if cascade_pages:
                    refetched, used, complete = await cls._refetch_descendants(
                        run.http,
                        cascade_pages,
                        cfg=cfg,
                        space=space,
                        space_key=space_key,
                        space_perms=space_perms,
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

                space_cursors[space_key] = space_high_water
                next_cursor = _encode_cursor(space_cursors)
                yield SyncPage(
                    upserts=tuple(upserts),
                    deleted_external_ids=frozenset(deleted),
                    next_cursor=next_cursor,
                    stale_scope_ids=frozenset(stale_scopes),
                    integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
                )

                has_more = api._has_more_results(
                    payload, batch_len=len(results), limit=api._PAGE_LIMIT
                )
                if not has_more:
                    break
                start += len(results)
            else:
                raise ConnectorError(
                    "confluence cql pagination exceeded safety limit",
                    code="confluence_api_error",
                )

    # --- helpers -------------------------------------------------------------

    @classmethod
    async def _fetch_read_restriction(
        cls,
        http: httpx.AsyncClient,
        *,
        cloud_id: str,
        content_id: str,
        cache: _RunCache,
    ) -> dict[str, Any] | None:
        """Fetch and memoize one page's read restriction layer with bounded retry."""
        if content_id in cache.restrictions:
            return cache.restrictions[content_id]
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                layer = await api.get_read_restrictions(
                    http, cloud_id=cloud_id, content_id=content_id
                )
                cache.restrictions[content_id] = layer
                return layer
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "confluence.acl_fetch_failed",
                        content_id=content_id,
                        code=exc.code,
                    )
                    cache.restrictions[content_id] = None
                    return None
        return None  # pragma: no cover — loop always returns

    @classmethod
    async def _build_page_docs(
        cls,
        http: httpx.AsyncClient,
        page: Mapping[str, Any],
        *,
        cfg: _ConfluenceConfig,
        space: Mapping[str, Any],
        space_key: str,
        space_perms: list[dict[str, object]],
        ctx: AclMappingContext | None,
        cap: int,
        cache: _RunCache,
    ) -> tuple[list[FetchedDoc], int]:
        """Build the page's :class:`FetchedDoc` plus any supported attachments."""
        page_id = page.get("id")
        if not isinstance(page_id, str) or not page_id:
            return [], 1
        raw_title = page.get("title")
        title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else page_id

        ancestor_ids, ancestor_titles = _extract_ancestors(page)

        # Fetch read restrictions for every ancestor AND the page itself.
        # Any missing/failed restriction fetch fails closed via _AclUnavailable.
        restriction_layers: list[dict[str, Any]] = []
        for chain_id in (*ancestor_ids, page_id):
            layer = await cls._fetch_read_restriction(
                http, cloud_id=cfg.cloud_id, content_id=chain_id, cache=cache
            )
            if layer is None:
                raise _AclUnavailable(page_id)
            restriction_layers.append(layer)

        effective_ctx = (
            ctx
            if ctx is not None
            else AclMappingContext(
                email_to_user_id=MappingProxyType({}),
                evaluated_at=datetime.fromtimestamp(0, tz=UTC),
            )
        )
        raw_acl: dict[str, object] = {
            "space_permissions": space_perms,
            "read_restrictions": restriction_layers,
        }
        principals = cls.map_acl(raw_acl, effective_ctx)

        page_scope_ids = frozenset(
            {f"space:{space_key}", *(f"page:{anc_id}" for anc_id in ancestor_ids)}
        )
        page_url = _page_deep_link(page, cfg=cfg, space=space, space_key=space_key, page_id=page_id)

        # Extract structured text from storage XHTML + breadcrumb header + comments.
        body_text = extract_storage_xhtml(_page_storage_value(page))
        header_parts = [f"Space: {space_key}"]
        if ancestor_titles:
            header_parts.append(f"Path: {' > '.join(ancestor_titles)}")
        sections = [" | ".join(header_parts), f"# {title}"]
        if body_text:
            sections.append(body_text)

        if cfg.include_comments:
            comments = await cls._fetch_comment_texts(http, cloud_id=cfg.cloud_id, page_id=page_id)
            if comments:
                sections.append("## Comments\n\n" + "\n\n".join(comments))

        page_doc = FetchedDoc(
            title=title,
            text="\n\n".join(sections),
            url=page_url,
            external_id=f"page:{page_id}",
            modified_at=_page_modified_at(page),
            acl=SourceAcl(principals=principals, scope_ids=page_scope_ids),
            mime_type="text/plain",
        )

        docs: list[FetchedDoc] = [page_doc]
        skipped = 0

        if cfg.include_attachments:
            att_docs, att_skipped = await cls._fetch_attachment_docs(
                http,
                cfg=cfg,
                space=space,
                page_id=page_id,
                page_url=page_url,
                principals=principals,
                attachment_scope_ids=page_scope_ids | {f"page:{page_id}"},
                cap=cap,
            )
            docs.extend(att_docs)
            skipped += att_skipped

        return docs, skipped

    @classmethod
    async def _fetch_comment_texts(
        cls, http: httpx.AsyncClient, *, cloud_id: str, page_id: str
    ) -> list[str]:
        """Fetch comments for a page; returns extracted non-empty comment texts."""
        comments = await api.list_page_comments(http, cloud_id=cloud_id, page_id=page_id)
        texts: list[str] = []
        for comment in comments:
            extracted = extract_storage_xhtml(_page_storage_value(comment))
            if extracted:
                texts.append(extracted)
        return texts

    @classmethod
    async def _fetch_attachment_docs(
        cls,
        http: httpx.AsyncClient,
        *,
        cfg: _ConfluenceConfig,
        space: Mapping[str, Any],
        page_id: str,
        page_url: str,
        principals: frozenset[str],
        attachment_scope_ids: frozenset[str],
        cap: int,
    ) -> tuple[list[FetchedDoc], int]:
        """Download supported attachments inheriting the parent page's exact ACL."""
        attachments = await api.list_page_attachments(http, cloud_id=cfg.cloud_id, page_id=page_id)
        docs: list[FetchedDoc] = []
        skipped = 0
        for attachment in attachments:
            att_id = attachment.get("id")
            if not isinstance(att_id, str) or not att_id:
                skipped += 1
                continue
            mime, declared_size = _attachment_mime_and_size(attachment)
            if mime is None or mime not in _PASSTHROUGH_MIMES:
                get_logger(__name__).info(
                    "confluence.skip_unsupported_attachment",
                    attachment_id=att_id,
                    mime=mime,
                )
                skipped += 1
                continue
            if declared_size is not None and declared_size > cap:
                get_logger(__name__).info(
                    "confluence.skip_oversize_attachment",
                    attachment_id=att_id,
                    size=declared_size,
                )
                skipped += 1
                continue
            payload = await api.download_attachment(
                http,
                cloud_id=cfg.cloud_id,
                page_id=page_id,
                attachment_id=att_id,
                max_bytes=cap,
            )
            if payload is None:
                get_logger(__name__).info(
                    "confluence.skip_oversize_attachment",
                    attachment_id=att_id,
                )
                skipped += 1
                continue
            raw_title = attachment.get("title")
            att_title = (
                raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else att_id
            )
            docs.append(
                FetchedDoc(
                    title=att_title,
                    text="",
                    url=_attachment_deep_link(
                        attachment,
                        page_url=page_url,
                        cfg=cfg,
                        space=space,
                        attachment_id=att_id,
                    ),
                    external_id=f"attachment:{att_id}",
                    modified_at=_page_modified_at(attachment),
                    acl=SourceAcl(
                        principals=principals,
                        scope_ids=attachment_scope_ids,
                    ),
                    data=payload,
                    mime_type=mime,
                )
            )
        return docs, skipped

    @classmethod
    async def _refetch_descendants(
        cls,
        http: httpx.AsyncClient,
        descendants: list[dict[str, Any]],
        *,
        cfg: _ConfluenceConfig,
        space: Mapping[str, Any],
        space_key: str,
        space_perms: list[dict[str, object]],
        ctx: AclMappingContext | None,
        cap: int,
        cache: _RunCache,
        already_emitted: set[str],
        budget: int,
    ) -> tuple[list[FetchedDoc], int, bool]:
        """Re-examine cascade descendants under a per-run refetch budget."""
        docs: list[FetchedDoc] = []
        used = 0
        seen_pages: set[str] = set()
        for page in descendants:
            page_id = page.get("id")
            if not isinstance(page_id, str) or not page_id:
                continue
            ext_id = f"page:{page_id}"
            if ext_id in already_emitted or page_id in seen_pages:
                continue
            seen_pages.add(page_id)
            if used >= budget:
                return docs, used, False
            used += 1
            try:
                page_docs, _ = await cls._build_page_docs(
                    http,
                    page,
                    cfg=cfg,
                    space=space,
                    space_key=space_key,
                    space_perms=space_perms,
                    ctx=ctx,
                    cap=cap,
                    cache=cache,
                )
            except _AclUnavailable:
                return docs, used, False
            for doc in page_docs:
                if doc.external_id is not None:
                    already_emitted.add(doc.external_id)
                docs.append(doc)
        return docs, used, True


__all__ = ("ConfluenceConnector", "extract_storage_xhtml")
