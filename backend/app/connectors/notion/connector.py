"""The Notion connector — read-only sync + ACL mirror + incremental cursor.

Issue #1129, ADR-0019 §2/§3/§4. The single module boundary that talks to
Notion (ADR-0004): plain ``httpx`` against Notion REST API v1 over the
framework's guarded, host-pinned ``run.http`` — no vendor SDK, no vault/DB
access, and no mutable module state.

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Notion OAuth 2.0 endpoints pinned to ``api.notion.com``;
* ``fetch_account_email(http)`` — post-exchange identity probe via
  ``GET /v1/users/me``;
* ``sync(source, run)`` — full enumeration across ``workspace``, ``page``, or
  ``database`` modes, extracting recursive blocks (headings, paragraphs, lists,
  tables, callouts, quotes, code) and structured database item properties with
  Notion deep links, capturing the ``last_edited_time`` baseline cursor
  **before** enumeration starts;
* ``fetch_changes(source, cursor, run)`` — page-shaped incremental replay using
  a versioned ``last_edited_time`` cursor (``notion-v1:<iso>[@<page_cursor>]``),
  reconciling archived/trashed/out-of-scope pages via ``deleted_external_ids``
  and container (database/parent-page) changes via ``stale_scope_ids`` +
  budget-bounded descendant re-examination (failing closed with
  ``PageIntegrity.INCOMPLETE`` on unprovable effects);
* ``map_acl(raw, ctx)`` — pure, fail-closed ACL mapper (:mod:`app.connectors.notion.acl`).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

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
from app.connectors.notion import api
from app.connectors.notion.acl import map_acl as _map_acl_impl
from app.connectors.oauth import OAuthSpec
from app.core.logging import get_logger
from app.domain.entities import Source

_MODES = ("workspace", "page", "database")
_ALLOWED_CONFIG_KEYS = frozenset({"mode", "root_page_id", "database_id"})

# Versioned cursor tag: ``notion-v1:<utc-iso-8601>[@<notion-page-cursor>]``.
_CURSOR_PREFIX = "notion-v1:"

# Recursive block extraction bounds (cycle & memory guards).
_MAX_BLOCK_DEPTH = 10
_MAX_BLOCKS_PER_PAGE = 500
_MAX_PAGE_TEXT_BYTES = 2 * 1024 * 1024  # 2 MiB
_MAX_ANCESTOR_DEPTH = 64

# Cascade descendant re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200


@dataclass(frozen=True, slots=True)
class _ModeConfig:
    """Validated ``{mode, root_page_id?, database_id?}`` triple."""

    mode: str
    root_page_id: str | None
    database_id: str | None


@dataclass(slots=True)
class _Ancestry:
    """Per-run memo of ``object_id -> parent_id`` for subtree scope proofs."""

    parents: dict[str, str | None] = field(default_factory=dict)
    unreadable: set[str] = field(default_factory=set)


@dataclass(slots=True)
class _BlockBudget:
    """Call-local counter bounding recursive block traversal for one page."""

    blocks_seen: int = 0
    bytes_written: int = 0
    child_page_ids: list[str] = field(default_factory=list)
    child_database_ids: list[str] = field(default_factory=list)

    def has_room(self) -> bool:
        return self.blocks_seen < _MAX_BLOCKS_PER_PAGE and self.bytes_written < _MAX_PAGE_TEXT_BYTES

    def record_block(self) -> None:
        self.blocks_seen += 1

    def try_append_line(self, rendered: str, lines: list[str]) -> None:
        encoded_len = len(rendered.encode("utf-8")) + 1
        if self.bytes_written + encoded_len <= _MAX_PAGE_TEXT_BYTES:
            lines.append(rendered)
            self.bytes_written += encoded_len


class _AncestryUnknown(Exception):
    """A page or container's ancestor chain could not be proven this run."""


def _mode_config(config: Mapping[str, object]) -> _ModeConfig:
    """Parse stored source config into the mode triple (fail closed)."""
    mode = config.get("mode")
    root_page_id = config.get("root_page_id")
    database_id = config.get("database_id")
    if mode not in _MODES:
        raise ConnectorConfigError(f"unknown notion mode {mode!r}")
    return _ModeConfig(
        mode=str(mode),
        root_page_id=str(root_page_id) if isinstance(root_page_id, str) and root_page_id else None,
        database_id=str(database_id) if isinstance(database_id, str) and database_id else None,
    )


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(UTC)


def _format_cursor(since: datetime, *, page_token: str | None = None) -> str:
    iso = since.astimezone(UTC).isoformat()
    if page_token is not None:
        return f"{_CURSOR_PREFIX}{iso}@{page_token}"
    return f"{_CURSOR_PREFIX}{iso}"


def _parse_cursor(cursor: str) -> tuple[datetime, str | None]:
    """Decode ``notion-v1:<iso>[@<page_token>]`` or raise ``CursorExpiredError``."""
    if not isinstance(cursor, str) or not cursor.startswith(_CURSOR_PREFIX):
        raise CursorExpiredError("notion cursor has an invalid or expired prefix")
    body = cursor[len(_CURSOR_PREFIX) :]
    if "@" in body:
        ts_raw, page_token = body.split("@", 1)
        if not page_token:
            raise CursorExpiredError("notion cursor carries an empty page token")
    else:
        ts_raw, page_token = body, None
    since = _parse_iso(ts_raw)
    if since is None:
        raise CursorExpiredError("notion cursor timestamp is malformed")
    return since, page_token


def _is_archived(obj: Mapping[str, Any]) -> bool:
    return obj.get("archived") is True or obj.get("in_trash") is True


def _parent_id_of(obj: Mapping[str, Any]) -> str | None:
    """Return the immediate parent page/database/block id, or ``None`` for workspace."""
    parent = obj.get("parent")
    if not isinstance(parent, Mapping):
        return None
    p_type = parent.get("type")
    if p_type == "page_id":
        val = parent.get("page_id")
        return val if isinstance(val, str) and val else None
    if p_type == "database_id":
        val = parent.get("database_id")
        return val if isinstance(val, str) and val else None
    if p_type == "data_source_id":
        for key in ("database_id", "data_source_id"):
            val = parent.get(key)
            if isinstance(val, str) and val:
                return val
        return None
    if p_type == "block_id":
        val = parent.get("block_id")
        return val if isinstance(val, str) and val else None
    return None


def _parent_kind_of(obj: Mapping[str, Any]) -> str | None:
    parent = obj.get("parent")
    if not isinstance(parent, Mapping):
        return None
    p_type = parent.get("type")
    return p_type if isinstance(p_type, str) else None


def _page_url(page: Mapping[str, Any], page_id: str) -> str:
    raw = page.get("url")
    if isinstance(raw, str) and raw.startswith("https://"):
        return raw
    compact = page_id.replace("-", "")
    return f"https://www.notion.so/{compact}"


def _plain_rich_text(items: object) -> str:
    """Join a Notion rich_text array into plain text."""
    if not isinstance(items, list):
        return ""
    parts: list[str] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        plain = item.get("plain_text")
        if isinstance(plain, str):
            parts.append(plain)
            continue
        text_obj = item.get("text")
        if isinstance(text_obj, Mapping):
            content = text_obj.get("content")
            if isinstance(content, str):
                parts.append(content)
    return "".join(parts)


def _extract_page_title(page: Mapping[str, Any], fallback_id: str) -> str:
    """Find the title property on a Notion page or database item."""
    properties = page.get("properties")
    if isinstance(properties, Mapping):
        for prop in properties.values():
            if isinstance(prop, Mapping) and prop.get("type") == "title":
                title = _plain_rich_text(prop.get("title")).strip()
                if title:
                    return title
    title_direct = _plain_rich_text(page.get("title")).strip()
    return title_direct or fallback_id


def _format_property_value(prop: Mapping[str, Any]) -> str:
    """Format one Notion page/database property into concise plain text."""
    prop_type = prop.get("type")
    if not isinstance(prop_type, str) or prop_type == "title":
        return ""
    if prop_type == "rich_text":
        return _plain_rich_text(prop.get("rich_text")).strip()
    if prop_type == "number":
        num = prop.get("number")
        return str(num) if num is not None and not isinstance(num, bool) else ""
    if prop_type in {"select", "status"}:
        opt = prop.get(prop_type)
        if isinstance(opt, Mapping):
            name = opt.get("name")
            if isinstance(name, str):
                return name.strip()
        return ""
    if prop_type == "multi_select":
        opts = prop.get("multi_select")
        if isinstance(opts, list):
            names = [
                opt["name"].strip()
                for opt in opts
                if isinstance(opt, Mapping) and isinstance(opt.get("name"), str) and opt["name"]
            ]
            return ", ".join(names)
        return ""
    if prop_type == "date":
        date_val = prop.get("date")
        if isinstance(date_val, Mapping):
            start = date_val.get("start")
            end = date_val.get("end")
            if isinstance(start, str) and start:
                if isinstance(end, str) and end:
                    return f"{start} -> {end}"
                return start
        return ""
    if prop_type == "checkbox":
        val = prop.get("checkbox")
        return "true" if val is True else ("false" if val is False else "")
    if prop_type in {"url", "email", "phone_number", "created_time", "last_edited_time"}:
        val = prop.get(prop_type)
        return val.strip() if isinstance(val, str) else ""
    if prop_type == "people":
        people = prop.get("people")
        if isinstance(people, list):
            labels: list[str] = []
            for person in people:
                if not isinstance(person, Mapping):
                    continue
                name = person.get("name")
                if isinstance(name, str) and name.strip():
                    labels.append(name.strip())
                    continue
                p_info = person.get("person")
                if isinstance(p_info, Mapping) and isinstance(p_info.get("email"), str):
                    labels.append(p_info["email"].strip())
            return ", ".join(labels)
        return ""
    if prop_type == "files":
        files = prop.get("files")
        if isinstance(files, list):
            names = [
                f["name"].strip()
                for f in files
                if isinstance(f, Mapping) and isinstance(f.get("name"), str) and f["name"]
            ]
            return ", ".join(names)
        return ""
    if prop_type == "formula":
        formula = prop.get("formula")
        if isinstance(formula, Mapping):
            f_type = formula.get("type")
            if f_type == "string":
                f_str = formula.get("string")
                if isinstance(f_str, str):
                    return f_str.strip()
            if f_type == "number" and formula.get("number") is not None:
                return str(formula["number"])
            if f_type == "boolean" and isinstance(formula.get("boolean"), bool):
                return "true" if formula["boolean"] else "false"
            if f_type == "date" and isinstance(formula.get("date"), Mapping):
                start = formula["date"].get("start")
                return start if isinstance(start, str) else ""
        return ""
    if prop_type == "rollup":
        rollup = prop.get("rollup")
        if isinstance(rollup, Mapping):
            r_type = rollup.get("type")
            if r_type == "number" and rollup.get("number") is not None:
                return str(rollup["number"])
            if r_type == "date" and isinstance(rollup.get("date"), Mapping):
                start = rollup["date"].get("start")
                return start if isinstance(start, str) else ""
            if r_type == "array" and isinstance(rollup.get("array"), list):
                items = [
                    _format_property_value(item)
                    for item in rollup["array"]
                    if isinstance(item, Mapping)
                ]
                return ", ".join(i for i in items if i)
        return ""
    if prop_type == "unique_id":
        uid = prop.get("unique_id")
        if isinstance(uid, Mapping) and uid.get("number") is not None:
            prefix = uid.get("prefix")
            if isinstance(prefix, str) and prefix:
                return f"{prefix}-{uid['number']}"
            return str(uid["number"])
        return ""
    return ""


def _format_page_properties(page: Mapping[str, Any]) -> str:
    """Render structured properties of a page/database row deterministically."""
    properties = page.get("properties")
    if not isinstance(properties, Mapping):
        return ""
    lines: list[str] = []
    for key in sorted(properties):
        prop = properties[key]
        if not isinstance(prop, Mapping):
            continue
        rendered = _format_property_value(prop)
        if rendered:
            lines.append(f"- {key}: {rendered}")
    if not lines:
        return ""
    return "Properties:\n" + "\n".join(lines)


def _format_block(block: Mapping[str, Any], *, depth: int) -> str:
    """Render one Notion block to readable plain/markdown text."""
    b_type = block.get("type")
    if not isinstance(b_type, str):
        return ""
    data = block.get(b_type)
    if not isinstance(data, Mapping):
        data = {}
    indent = "  " * depth

    if b_type == "heading_1":
        text = _plain_rich_text(data.get("rich_text")).strip()
        return f"# {text}" if text else ""
    if b_type == "heading_2":
        text = _plain_rich_text(data.get("rich_text")).strip()
        return f"## {text}" if text else ""
    if b_type == "heading_3":
        text = _plain_rich_text(data.get("rich_text")).strip()
        return f"### {text}" if text else ""
    if b_type == "paragraph":
        text = _plain_rich_text(data.get("rich_text")).strip()
        return f"{indent}{text}" if text else ""
    if b_type == "bulleted_list_item":
        text = _plain_rich_text(data.get("rich_text")).strip()
        return f"{indent}- {text}" if text else ""
    if b_type == "numbered_list_item":
        text = _plain_rich_text(data.get("rich_text")).strip()
        return f"{indent}1. {text}" if text else ""
    if b_type == "to_do":
        text = _plain_rich_text(data.get("rich_text")).strip()
        mark = "x" if data.get("checked") is True else " "
        return f"{indent}- [{mark}] {text}" if text else ""
    if b_type == "toggle":
        text = _plain_rich_text(data.get("rich_text")).strip()
        return f"{indent}> {text}" if text else ""
    if b_type == "callout":
        text = _plain_rich_text(data.get("rich_text")).strip()
        icon = data.get("icon")
        emoji = (
            icon.get("emoji")
            if isinstance(icon, Mapping) and isinstance(icon.get("emoji"), str)
            else ""
        )
        prefix = f"{emoji} " if emoji else ""
        return f"{indent}> [Callout] {prefix}{text}" if text else ""
    if b_type == "quote":
        text = _plain_rich_text(data.get("rich_text")).strip()
        return f"{indent}> {text}" if text else ""
    if b_type == "code":
        text = _plain_rich_text(data.get("rich_text"))
        lang = data.get("language")
        lang_tag = lang if isinstance(lang, str) and lang != "plain text" else ""
        return f"```{lang_tag}\n{text}\n```" if text else ""
    if b_type == "table_row":
        cells = data.get("cells")
        if isinstance(cells, list):
            rendered_cells = [_plain_rich_text(cell).replace("\n", " ").strip() for cell in cells]
            return "| " + " | ".join(rendered_cells) + " |"
        return ""
    if b_type == "divider":
        return "---"
    if b_type in {"bookmark", "embed", "link_preview"}:
        url = data.get("url")
        caption = _plain_rich_text(data.get("caption")).strip()
        if isinstance(url, str) and url:
            return f"{indent}[{caption or url}]({url})"
        return ""
    if b_type == "equation":
        expr = data.get("expression")
        return f"{indent}{expr}" if isinstance(expr, str) and expr else ""
    if b_type == "child_page":
        title = data.get("title")
        return f"{indent}[Child Page: {title}]" if isinstance(title, str) and title else ""
    if b_type == "child_database":
        title = data.get("title")
        return f"{indent}[Child Database: {title}]" if isinstance(title, str) and title else ""
    return ""


def _build_raw_acl(page: Mapping[str, Any], *, user_emails: Mapping[str, str]) -> dict[str, object]:
    """Assemble the fail-closed raw ACL payload handed to :func:`map_acl`.

    Explicitly fails closed when Notion's workspace token does not provide
    per-page permission grants and the page is not published to the web:
    ``permissions`` stays empty, so ``map_acl`` returns ``frozenset()``
    (counted in ``unmapped_acl_count``, never widened to ``tenant``).
    """
    archived = page.get("archived") is True
    in_trash = page.get("in_trash") is True
    inherited_disabled = (
        page.get("inherited_permissions_disabled") is True or page.get("is_restricted") is True
    )
    entries: list[dict[str, object]] = []

    raw_perms = page.get("permissions")
    if isinstance(raw_perms, list):
        for entry in raw_perms:
            if not isinstance(entry, Mapping):
                continue
            normalized = dict(entry)
            if (
                normalized.get("type") in {"person", "user"}
                and "email" not in normalized
                and not isinstance(normalized.get("person"), Mapping)
            ):
                uid = normalized.get("user_id") or normalized.get("id")
                if isinstance(uid, str) and uid in user_emails:
                    normalized["email"] = user_emails[uid]
            entries.append(normalized)

    public_url = page.get("public_url")
    if (
        not archived
        and not in_trash
        and isinstance(public_url, str)
        and public_url.startswith("https://")
    ):
        entries.append({"type": "public", "role": "can_read", "inherited": False})

    return {
        "archived": archived,
        "in_trash": in_trash,
        "inherited_permissions_disabled": inherited_disabled,
        "permissions": entries,
    }


def _needs_user_lookup(page: Mapping[str, Any]) -> bool:
    """True iff any explicit permission entry references a user_id without an email."""
    raw_perms = page.get("permissions")
    if not isinstance(raw_perms, list):
        return False
    for entry in raw_perms:
        if not isinstance(entry, Mapping):
            continue
        if (
            entry.get("type") in {"person", "user"}
            and "email" not in entry
            and not isinstance(entry.get("person"), Mapping)
            and isinstance(entry.get("user_id") or entry.get("id"), str)
        ):
            return True
    return False


@dataclass(frozen=True, eq=False, repr=False)
class NotionConnector:
    """The managed Notion connector (issue #1129, ADR-0019)."""

    name = "notion"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate closed Notion source config modes (INV-8).

        * ``workspace``: sync all accessible pages & databases (no ids);
        * ``page``: sync a root page subtree (requires ``root_page_id``);
        * ``database``: sync a database's items (requires ``database_id``).
        """
        unknown = sorted(set(config) - _ALLOWED_CONFIG_KEYS)
        if unknown:
            raise ConnectorConfigError(f"unexpected notion config key(s): {', '.join(unknown)}")

        mode = config.get("mode")
        root_page_id = config.get("root_page_id")
        database_id = config.get("database_id")
        if mode not in _MODES:
            raise ConnectorConfigError(f"notion mode must be one of {_MODES}")

        if mode == "workspace":
            if root_page_id is not None or database_id is not None:
                raise ConnectorConfigError("workspace mode takes no root_page_id/database_id")
            return {"mode": "workspace"}

        if mode == "page":
            if database_id is not None:
                raise ConnectorConfigError("page mode takes no database_id")
            if not isinstance(root_page_id, str) or not root_page_id.strip():
                raise ConnectorConfigError("page mode requires a non-empty root_page_id")
            return {"mode": "page", "root_page_id": root_page_id.strip()}

        # database
        if root_page_id is not None:
            raise ConnectorConfigError("database mode takes no root_page_id")
        if not isinstance(database_id, str) or not database_id.strip():
            raise ConnectorConfigError("database mode requires a non-empty database_id")
        return {"mode": "database", "database_id": database_id.strip()}

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Notion OAuth 2.0 endpoints pinned to ``api.notion.com`` (ADR-0019)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://api.notion.com/v1/oauth/authorize",
            token_url="https://api.notion.com/v1/oauth/token",
            scopes=("read_content",),
            client_id=get_settings().notion_oauth_client_id,
            client_secret=get_settings().notion_oauth_client_secret,
            allowed_hosts=("api.notion.com",),
            extra_authorize_params={"owner": "user"},
            token_request_format="json",
            token_auth_method="basic",
            extra_token_headers={"Notion-Version": api.NOTION_API_VERSION},
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange identity probe via ``GET /v1/users/me``."""
        return await api.fetch_account_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed Notion ACL mapper (see ``acl.py``)."""
        return _map_acl_impl(raw, ctx)

    # --- health -------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Bounded token-validity probe via ``GET /v1/users/me`` (never raises)."""
        try:
            bot = await api.get_bot_user(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health value
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        name = bot.get("name")
        detail = name if isinstance(name, str) and name else "ok"
        return ConnectorHealth(healthy=True, detail=detail)

    # --- full sync ----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full Notion enumeration per mode with baseline cursor captured FIRST."""
        cfg = _mode_config(source.config)
        baseline = datetime.now(UTC)

        pages, chains = await cls._enumerate_full(run.http, cfg)
        user_emails = await cls._maybe_load_user_emails(run.http, pages)

        docs: list[FetchedDoc] = []
        skipped = 0
        for page in pages:
            page_id = page.get("id")
            if not isinstance(page_id, str) or not page_id:
                skipped += 1
                continue
            if _is_archived(page):
                skipped += 1
                continue
            doc, _ = await cls._build_page_doc(
                run.http,
                page,
                scope_chain=chains.get(page_id, ()),
                ctx=run.acl_context,
                user_emails=user_emails,
            )
            if doc is None:
                skipped += 1
                continue
            docs.append(doc)

        return FullSyncResult(
            docs=tuple(docs),
            baseline_cursor=_format_cursor(baseline),
            skipped_count=skipped,
        )

    @classmethod
    async def _maybe_load_user_emails(
        cls, http: httpx.AsyncClient, pages: list[dict[str, Any]]
    ) -> dict[str, str]:
        if not any(_needs_user_lookup(p) for p in pages):
            return {}
        try:
            return await api.list_users_email_map(http)
        except ConnectorError as exc:
            get_logger(__name__).warning("notion.users_list_failed", code=exc.code)
            return {}

    @classmethod
    async def _enumerate_full(
        cls, http: httpx.AsyncClient, cfg: _ModeConfig
    ) -> tuple[list[dict[str, Any]], dict[str, tuple[str, ...]]]:
        """Enumerate in-scope pages & database items plus their container scope chains."""
        if cfg.mode == "database":
            assert cfg.database_id is not None  # noqa: S101
            db = await api.get_database(http, cfg.database_id)
            if _is_archived(db):
                return [], {}
            items = await cls._query_all_database_items(http, cfg.database_id)
            live = [
                item for item in items if not _is_archived(item) and isinstance(item.get("id"), str)
            ]
            db_chains: dict[str, tuple[str, ...]] = {
                str(item["id"]): (cfg.database_id,) for item in live
            }
            return live, db_chains

        if cfg.mode == "page":
            assert cfg.root_page_id is not None  # noqa: S101
            root = await api.get_page(http, cfg.root_page_id)
            if _is_archived(root):
                return [], {}
            return await cls._enumerate_page_tree(http, root, root_chain=())

        # workspace mode: search all pages & databases, then query databases for completeness.
        objects: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            payload = await api.search_page(http, start_cursor=cursor, sort_descending=True)
            results = payload.get("results")
            if isinstance(results, list):
                objects.extend(entry for entry in results if isinstance(entry, dict))
            if payload.get("has_more") is True and isinstance(payload.get("next_cursor"), str):
                next_cursor = payload["next_cursor"]
                if next_cursor:
                    cursor = next_cursor
                    continue
            break

        by_id: dict[str, dict[str, Any]] = {}
        pages_by_id: dict[str, dict[str, Any]] = {}
        databases: list[dict[str, Any]] = []
        for obj in objects:
            oid = obj.get("id")
            if not isinstance(oid, str) or not oid:
                continue
            by_id[oid] = obj
            if _is_archived(obj):
                continue
            if obj.get("object") == "database":
                databases.append(obj)
            elif obj.get("object") == "page":
                pages_by_id[oid] = obj

        for db in databases:
            db_id = str(db["id"])
            db_items = await cls._query_all_database_items(http, db_id)
            for item in db_items:
                iid = item.get("id")
                if not isinstance(iid, str) or not iid or _is_archived(item):
                    continue
                by_id[iid] = item
                pages_by_id.setdefault(iid, item)

        def chain_of(page: Mapping[str, Any]) -> tuple[str, ...]:
            chain: list[str] = []
            current = _parent_id_of(page)
            depth = 0
            while isinstance(current, str) and depth < _MAX_ANCESTOR_DEPTH:
                if current in chain:
                    break
                chain.append(current)
                parent_obj = by_id.get(current)
                if parent_obj is None:
                    break
                current = _parent_id_of(parent_obj)
                depth += 1
            return tuple(chain)

        pages = list(pages_by_id.values())
        chains = {str(p["id"]): chain_of(p) for p in pages}
        return pages, chains

    @classmethod
    async def _enumerate_page_tree(
        cls,
        http: httpx.AsyncClient,
        root_page: dict[str, Any],
        *,
        root_chain: tuple[str, ...],
    ) -> tuple[list[dict[str, Any]], dict[str, tuple[str, ...]]]:
        """BFS a Notion page subtree (child pages + child databases)."""
        root_id = str(root_page["id"])
        pages: list[dict[str, Any]] = [root_page]
        chains: dict[str, tuple[str, ...]] = {root_id: root_chain}
        seen: set[str] = {root_id}
        queue: list[tuple[str, tuple[str, ...]]] = [(root_id, root_chain + (root_id,))]

        while queue:
            parent_id, chain = queue.pop(0)
            if len(chain) >= _MAX_ANCESTOR_DEPTH:
                continue
            child_pages, child_dbs = await cls._list_direct_child_containers(http, parent_id)
            for child_page_id in child_pages:
                if child_page_id in seen:
                    continue
                seen.add(child_page_id)
                try:
                    child_page = await api.get_page(http, child_page_id)
                except ConnectorError as exc:
                    if exc.code == "notion_not_found":
                        continue
                    raise
                if _is_archived(child_page):
                    continue
                pages.append(child_page)
                chains[child_page_id] = chain
                queue.append((child_page_id, chain + (child_page_id,)))
            for db_id in child_dbs:
                if db_id in seen:
                    continue
                seen.add(db_id)
                db_chain = chain + (db_id,)
                db_items = await cls._query_all_database_items(http, db_id)
                for item in db_items:
                    iid = item.get("id")
                    if not isinstance(iid, str) or not iid or iid in seen or _is_archived(item):
                        continue
                    seen.add(iid)
                    pages.append(item)
                    chains[iid] = db_chain
        return pages, chains

    @classmethod
    async def _list_direct_child_containers(
        cls, http: httpx.AsyncClient, block_id: str
    ) -> tuple[list[str], list[str]]:
        """Discover ``child_page`` and ``child_database`` block ids under ``block_id``."""
        child_pages: list[str] = []
        child_dbs: list[str] = []
        cursor: str | None = None
        seen_blocks = 0
        while seen_blocks < _MAX_BLOCKS_PER_PAGE:
            payload = await api.list_block_children_page(http, block_id, start_cursor=cursor)
            results = payload.get("results")
            if isinstance(results, list):
                for block in results:
                    if not isinstance(block, Mapping):
                        continue
                    seen_blocks += 1
                    bid = block.get("id")
                    b_type = block.get("type")
                    if not isinstance(bid, str) or not bid:
                        continue
                    if b_type == "child_page":
                        child_pages.append(bid)
                    elif b_type == "child_database":
                        child_dbs.append(bid)
            if payload.get("has_more") is True and isinstance(payload.get("next_cursor"), str):
                next_cursor = payload["next_cursor"]
                if next_cursor:
                    cursor = next_cursor
                    continue
            break
        return child_pages, child_dbs

    @classmethod
    async def _query_all_database_items(
        cls,
        http: httpx.AsyncClient,
        database_id: str,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Paginate all items in a Notion database (optionally capped at ``limit``)."""
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            payload = await api.query_database_page(http, database_id, start_cursor=cursor)
            results = payload.get("results")
            if isinstance(results, list):
                for entry in results:
                    if isinstance(entry, dict):
                        items.append(entry)
                        if limit is not None and len(items) > limit:
                            return items
            if payload.get("has_more") is True and isinstance(payload.get("next_cursor"), str):
                next_cursor = payload["next_cursor"]
                if next_cursor:
                    cursor = next_cursor
                    continue
            break
        return items

    # --- page + block extraction --------------------------------------------

    @classmethod
    async def _extract_blocks(
        cls,
        http: httpx.AsyncClient,
        block_id: str,
        *,
        depth: int,
        budget: _BlockBudget,
    ) -> list[str]:
        """Recursively render Notion blocks into readable text lines (bounded)."""
        if depth > _MAX_BLOCK_DEPTH or budget.blocks_seen >= _MAX_BLOCKS_PER_PAGE:
            return []
        lines: list[str] = []
        cursor: str | None = None
        while budget.has_room():
            payload = await api.list_block_children_page(http, block_id, start_cursor=cursor)
            results = payload.get("results")
            if isinstance(results, list):
                for block in results:
                    if not isinstance(block, Mapping):
                        continue
                    if not budget.has_room():
                        break
                    budget.record_block()
                    bid = block.get("id")
                    b_type = block.get("type")
                    if b_type == "child_page" and isinstance(bid, str) and bid:
                        budget.child_page_ids.append(bid)
                    elif b_type == "child_database" and isinstance(bid, str) and bid:
                        budget.child_database_ids.append(bid)

                    rendered = _format_block(block, depth=depth)
                    if rendered:
                        budget.try_append_line(rendered, lines)

                    if (
                        block.get("has_children") is True
                        and b_type not in {"child_page", "child_database"}
                        and isinstance(bid, str)
                        and bid
                        and depth < _MAX_BLOCK_DEPTH
                    ):
                        nested = await cls._extract_blocks(
                            http, bid, depth=depth + 1, budget=budget
                        )
                        lines.extend(nested)
            if payload.get("has_more") is True and isinstance(payload.get("next_cursor"), str):
                next_cursor = payload["next_cursor"]
                if next_cursor:
                    cursor = next_cursor
                    continue
            break
        return lines

    @classmethod
    async def _build_page_doc(
        cls,
        http: httpx.AsyncClient,
        page: Mapping[str, Any],
        *,
        scope_chain: tuple[str, ...],
        ctx: AclMappingContext | None,
        user_emails: Mapping[str, str],
    ) -> tuple[FetchedDoc | None, _BlockBudget]:
        """Convert one live Notion page/database item into a domain ``FetchedDoc``."""
        page_id = page.get("id")
        if not isinstance(page_id, str) or not page_id:
            return None, _BlockBudget()

        title = _extract_page_title(page, page_id)
        budget = _BlockBudget()
        block_lines = await cls._extract_blocks(http, page_id, depth=0, budget=budget)
        props_text = _format_page_properties(page)

        sections: list[str] = [f"# {title}"]
        if props_text:
            sections.append(props_text)
        if block_lines:
            sections.append("\n".join(block_lines))
        full_text = "\n\n".join(sections).strip()

        raw_acl = _build_raw_acl(page, user_emails=user_emails)
        effective_ctx = (
            ctx
            if ctx is not None
            else AclMappingContext(
                email_to_user_id=MappingProxyType({}),
                evaluated_at=datetime.fromtimestamp(0, tz=UTC),
            )
        )
        principals = cls.map_acl(raw_acl, effective_ctx)

        scope_ids = set(scope_chain)
        parent_id = _parent_id_of(page)
        if parent_id is not None:
            scope_ids.add(parent_id)

        doc = FetchedDoc(
            title=title,
            text=full_text,
            url=_page_url(page, page_id),
            external_id=page_id,
            modified_at=_parse_iso(page.get("last_edited_time")),
            acl=SourceAcl(principals=principals, scope_ids=frozenset(scope_ids)),
            mime_type="text/plain",
        )
        return doc, budget

    # --- ancestry helpers for subtree scope proofs --------------------------

    @classmethod
    async def _parent_of(
        cls,
        http: httpx.AsyncClient,
        obj_id: str,
        *,
        memo: _Ancestry,
        strict: bool,
    ) -> str | None:
        if obj_id in memo.parents:
            return memo.parents[obj_id]
        if obj_id in memo.unreadable:
            if strict:
                raise _AncestryUnknown(obj_id)
            return None
        try:
            entry = await api.get_page(http, obj_id)
        except ConnectorError:
            try:
                entry = await api.get_database(http, obj_id)
            except ConnectorError as exc:
                memo.unreadable.add(obj_id)
                if strict:
                    raise _AncestryUnknown(obj_id) from exc
                return None
        resolved = _parent_id_of(entry)
        memo.parents[obj_id] = resolved
        return resolved

    @classmethod
    async def _walk_up(
        cls,
        http: httpx.AsyncClient,
        start_id: str,
        *,
        memo: _Ancestry,
        strict: bool,
        stop_at: str | None = None,
    ) -> tuple[str, ...]:
        ancestors: list[str] = []
        current = start_id
        for _ in range(_MAX_ANCESTOR_DEPTH):
            parent = await cls._parent_of(http, current, memo=memo, strict=strict)
            if parent is None:
                return tuple(ancestors)
            if parent == stop_at:
                ancestors.append(parent)
                return tuple(ancestors)
            if parent in ancestors:
                if strict:
                    raise _AncestryUnknown(parent)
                break
            ancestors.append(parent)
            current = parent
        else:
            if strict:
                raise _AncestryUnknown(current)
        return tuple(ancestors)

    @classmethod
    async def _is_within_root(
        cls,
        http: httpx.AsyncClient,
        item: Mapping[str, Any],
        cfg: _ModeConfig,
        *,
        memo: _Ancestry,
    ) -> bool:
        if cfg.mode != "page" or cfg.root_page_id is None:
            return True
        item_id = item.get("id")
        if item_id == cfg.root_page_id:
            return True
        parent = _parent_id_of(item)
        if parent is None:
            return False
        if parent == cfg.root_page_id:
            return True
        chain = await cls._walk_up(http, parent, memo=memo, strict=True, stop_at=cfg.root_page_id)
        return cfg.root_page_id in chain

    @classmethod
    async def _container_relation(
        cls,
        http: httpx.AsyncClient,
        container_id: str,
        cfg: _ModeConfig,
        *,
        memo: _Ancestry,
    ) -> str:
        if cfg.mode != "page" or cfg.root_page_id is None:
            return "inside"
        if container_id == cfg.root_page_id:
            return "inside"

        inside_unprovable = False
        try:
            chain = await cls._walk_up(
                http, container_id, memo=memo, strict=True, stop_at=cfg.root_page_id
            )
            if cfg.root_page_id in chain:
                return "inside"
        except _AncestryUnknown:
            inside_unprovable = True

        above_chain = await cls._walk_up(
            http, cfg.root_page_id, memo=memo, strict=True, stop_at=container_id
        )
        if container_id in above_chain:
            return "above"

        if inside_unprovable:
            raise _AncestryUnknown(container_id)
        return "outside"

    @classmethod
    async def _change_scope_chain(
        cls,
        http: httpx.AsyncClient,
        item: Mapping[str, Any],
        cfg: _ModeConfig,
        *,
        memo: _Ancestry,
    ) -> tuple[str, ...]:
        chain: list[str] = []
        if cfg.mode == "database" and cfg.database_id is not None:
            chain.append(cfg.database_id)
        parent = _parent_id_of(item)
        if isinstance(parent, str) and parent not in chain:
            chain.append(parent)
            uppers = await cls._walk_up(http, parent, memo=memo, strict=False)
            chain.extend(a for a in uppers if a not in chain)
        return tuple(chain)

    # --- incremental sync ---------------------------------------------------

    @classmethod
    async def fetch_changes(
        cls, source: Source, cursor: str, run: ConnectorRun
    ) -> AsyncIterator[SyncPage]:
        """Replay Notion updates since ``cursor`` as §3 :class:`SyncPage`\\ s.

        Raises :class:`CursorExpiredError` before yielding any page if the
        cursor is malformed or rejected with HTTP 410.
        """
        cfg = _mode_config(source.config)
        since, page_token = _parse_cursor(cursor)
        refetch_budget = _CASCADE_REFETCH_BUDGET
        memo = _Ancestry()
        max_edited = since
        checked_db_root = False

        while True:
            stale_scopes: set[str] = set()
            deleted: set[str] = set()
            upserts_by_id: dict[str, FetchedDoc] = {}
            refetch_dbs: set[str] = set()
            refetch_pages: set[str] = set()
            incomplete = False
            stop_pagination = False

            if cfg.mode == "database":
                assert cfg.database_id is not None  # noqa: S101
                if not checked_db_root:
                    checked_db_root = True
                    db_obj = await api.get_database(run.http, cfg.database_id)
                    db_edited = _parse_iso(db_obj.get("last_edited_time"))
                    if db_edited is not None and db_edited > max_edited:
                        max_edited = db_edited
                    if _is_archived(db_obj):
                        stale_scopes.add(cfg.database_id)
                        yield SyncPage(
                            upserts=(),
                            deleted_external_ids=frozenset(),
                            next_cursor=_format_cursor(max_edited),
                            stale_scope_ids=frozenset(stale_scopes),
                            integrity=PageIntegrity.COMPLETE,
                        )
                        return
                    if db_edited is not None and db_edited >= since:
                        stale_scopes.add(cfg.database_id)

                payload = await api.query_database_page(
                    run.http,
                    cfg.database_id,
                    start_cursor=page_token,
                    filter_obj={
                        "timestamp": "last_edited_time",
                        "last_edited_time": {"on_or_after": since.isoformat()},
                    },
                    sorts=[{"timestamp": "last_edited_time", "direction": "descending"}],
                )
            else:
                payload = await api.search_page(
                    run.http, start_cursor=page_token, sort_descending=True
                )

            raw_results = payload.get("results")
            results = raw_results if isinstance(raw_results, list) else []
            dict_results = [r for r in results if isinstance(r, dict)]
            user_emails = await cls._maybe_load_user_emails(run.http, dict_results)

            for item in results:
                if not isinstance(item, dict):
                    incomplete = True
                    continue
                item_id = item.get("id")
                obj_type = item.get("object")
                if not isinstance(item_id, str) or not item_id or not isinstance(obj_type, str):
                    incomplete = True
                    continue

                edited = _parse_iso(item.get("last_edited_time"))
                if edited is not None:
                    if edited < since:
                        if cfg.mode != "database":
                            stop_pagination = True
                            break
                        continue
                    if edited > max_edited:
                        max_edited = edited

                if obj_type == "database":
                    try:
                        relation = await cls._container_relation(run.http, item_id, cfg, memo=memo)
                    except _AncestryUnknown:
                        get_logger(__name__).warning(
                            "notion.container_scope_unprovable", container_id=item_id
                        )
                        incomplete = True
                        continue
                    if relation == "outside":
                        continue
                    stale_scopes.add(item_id)
                    if not _is_archived(item):
                        refetch_dbs.add(item_id)
                    continue

                if obj_type != "page":
                    incomplete = True
                    continue

                if _is_archived(item):
                    deleted.add(item_id)
                    stale_scopes.add(item_id)
                    continue

                try:
                    within_root = await cls._is_within_root(run.http, item, cfg, memo=memo)
                except _AncestryUnknown:
                    get_logger(__name__).warning("notion.page_scope_unprovable", page_id=item_id)
                    incomplete = True
                    continue
                if not within_root:
                    deleted.add(item_id)
                    continue

                chain = await cls._change_scope_chain(run.http, item, cfg, memo=memo)
                doc, budget = await cls._build_page_doc(
                    run.http,
                    item,
                    scope_chain=chain,
                    ctx=run.acl_context,
                    user_emails=user_emails,
                )
                if doc is None:
                    incomplete = True
                    continue
                upserts_by_id[item_id] = doc

                if budget.child_page_ids or budget.child_database_ids:
                    stale_scopes.add(item_id)
                    refetch_pages.add(item_id)
                    for child_db_id in budget.child_database_ids:
                        stale_scopes.add(child_db_id)
                        refetch_dbs.add(child_db_id)

            # In-run descendant re-examination for cascaded databases & parent pages.
            for db_id in sorted(refetch_dbs):
                refetched, removed, used, complete = await cls._refetch_database_scope(
                    run.http,
                    db_id,
                    ctx=run.acl_context,
                    user_emails=user_emails,
                    budget=refetch_budget,
                )
                refetch_budget -= used
                for doc in refetched:
                    if doc.external_id is not None:
                        upserts_by_id[doc.external_id] = doc
                deleted.update(removed)
                if not complete:
                    incomplete = True

            for parent_page_id in sorted(refetch_pages):
                refetched, removed, used, complete = await cls._refetch_page_children_scope(
                    run.http,
                    parent_page_id,
                    ctx=run.acl_context,
                    user_emails=user_emails,
                    budget=refetch_budget,
                )
                refetch_budget -= used
                for doc in refetched:
                    if doc.external_id is not None:
                        upserts_by_id[doc.external_id] = doc
                deleted.update(removed)
                if not complete:
                    incomplete = True

            raw_next = payload.get("next_cursor")
            has_more = (
                payload.get("has_more") is True and isinstance(raw_next, str) and bool(raw_next)
            )
            terminal = stop_pagination or not has_more
            if terminal:
                next_cur = _format_cursor(max_edited)
            else:
                next_cur = _format_cursor(since, page_token=str(raw_next))

            yield SyncPage(
                upserts=tuple(upserts_by_id.values()),
                deleted_external_ids=frozenset(deleted),
                next_cursor=next_cur,
                stale_scope_ids=frozenset(stale_scopes),
                integrity=PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE,
            )
            if terminal:
                return
            page_token = str(raw_next)

    @classmethod
    async def _refetch_database_scope(
        cls,
        http: httpx.AsyncClient,
        database_id: str,
        *,
        ctx: AclMappingContext | None,
        user_emails: Mapping[str, str],
        budget: int,
    ) -> tuple[list[FetchedDoc], set[str], int, bool]:
        """Re-examine a cascaded database's items within ``budget`` (ADR-0019 §3)."""
        docs: list[FetchedDoc] = []
        removed: set[str] = set()
        used = 0
        try:
            items = await cls._query_all_database_items(http, database_id, limit=budget)
        except ConnectorError:
            return [], set(), 0, False

        for item in items:
            iid = item.get("id")
            if not isinstance(iid, str) or not iid:
                return docs, removed, used, False
            if used >= budget:
                return docs, removed, used, False
            used += 1
            if _is_archived(item):
                removed.add(iid)
                continue
            try:
                doc, _ = await cls._build_page_doc(
                    http,
                    item,
                    scope_chain=(database_id,),
                    ctx=ctx,
                    user_emails=user_emails,
                )
            except ConnectorError:
                return docs, removed, used, False
            if doc is not None:
                docs.append(doc)
        return docs, removed, used, True

    @classmethod
    async def _refetch_page_children_scope(
        cls,
        http: httpx.AsyncClient,
        parent_page_id: str,
        *,
        ctx: AclMappingContext | None,
        user_emails: Mapping[str, str],
        budget: int,
    ) -> tuple[list[FetchedDoc], set[str], int, bool]:
        """Re-examine direct child pages of a cascaded parent page within ``budget``."""
        docs: list[FetchedDoc] = []
        removed: set[str] = set()
        used = 0
        try:
            child_pages, _ = await cls._list_direct_child_containers(http, parent_page_id)
        except ConnectorError:
            return [], set(), 0, False

        for child_id in child_pages:
            if used >= budget:
                return docs, removed, used, False
            used += 1
            try:
                child = await api.get_page(http, child_id)
            except ConnectorError as exc:
                if exc.code == "notion_not_found":
                    removed.add(child_id)
                    continue
                return docs, removed, used, False
            if _is_archived(child):
                removed.add(child_id)
                continue
            try:
                doc, _ = await cls._build_page_doc(
                    http,
                    child,
                    scope_chain=(parent_page_id,),
                    ctx=ctx,
                    user_emails=user_emails,
                )
            except ConnectorError:
                return docs, removed, used, False
            if doc is not None:
                docs.append(doc)
        return docs, removed, used, True


__all__ = ("NotionConnector",)
