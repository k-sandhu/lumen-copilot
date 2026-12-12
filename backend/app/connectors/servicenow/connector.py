"""The ServiceNow connector — read-only sync, ACL mirroring & incremental sync.

Issue #1158, ADR-0019 §2/§3/§5. The single module boundary that talks to
ServiceNow (ADR-0004): plain httpx against the ServiceNow Table API over the
framework's guarded, authenticated ``run.http`` — no vendor SDK, no
vault/DB/config-secret access from connector code (ADR-0019 §4 prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — ServiceNow OAuth 2.0 endpoints against the validated
  configured instance host (``<instance>.service-now.com``) with a strictly
  pinned single-host allowlist;
* ``fetch_account_email(http)`` — post-exchange identity probe (``sys_user``);
* ``sync(source, run)`` — full read-only enumeration of configured ServiceNow
  tables (``kb_knowledge``, ``incident``, ``change_request``), capturing the
  baseline ``sys_updated_on`` cursor **before** enumeration begins;
* ``fetch_changes(source, cursor, run)`` — incremental ``sys_updated_on``
  replay plus ``sys_audit_delete`` reconciliation, KB-base and user-criteria
  cascade invalidation (``stale_scope_ids`` + budget-bounded re-examination),
  and fail-closed ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed KB user-criteria and
  incident/change caller/assigned_to/assignment_group ACL mirroring
  (:mod:`app.connectors.servicenow.acl`).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from types import MappingProxyType
from typing import Any
from urllib.parse import quote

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
from app.connectors.servicenow import api
from app.connectors.servicenow.acl import map_acl as _map_acl_impl
from app.core.logging import get_logger
from app.domain.entities import Source

# Default placeholder host when SERVICENOW_INSTANCE_HOST is blank in unconfigured
# deployments (so conformance & boot checks remain well-formed).
DEFAULT_INSTANCE_HOST = "instance.service-now.com"

# Supported ServiceNow tables (in canonical sync order).
DEFAULT_TABLES: tuple[str, ...] = ("kb_knowledge", "incident", "change_request")
SUPPORTED_TABLES = frozenset({"kb_knowledge", "incident", "change_request"})

# Validation pattern for ServiceNow sys_ids (prevents encoded-query injection).
_SYS_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Simple email pattern for watch_list entries that hold raw emails rather than sys_ids.
_EMAIL_LIKE_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Whitespace normalization for extracted KB HTML.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Non-content tags dropped from ServiceNow KB article HTML.
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_HEADING_LEVELS = MappingProxyType({"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6})
_BLOCK_TAGS = frozenset({"p", "div", "br", "section", "article", "blockquote", "pre"})

# Cascade re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Cursor schema version.
_CURSOR_VERSION = 1

# Allowed top-level source config keys.
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "instance_host",
        "tables",
        "kb_base_ids",
        "include_comments",
        "collection_id",
    }
)


class _AclUnavailable(Exception):
    """Required ACL metadata (KB base, user criteria, or user directory) could not be fetched."""


@dataclass(frozen=True, slots=True)
class _ServiceNowConfig:
    """Validated ServiceNow source configuration."""

    instance_host: str | None
    tables: tuple[str, ...]
    kb_base_ids: tuple[str, ...]
    include_comments: bool


@dataclass(slots=True)
class _RunCache:
    """Call-local memo of KB bases, user criteria, and sys_user records for one run."""

    kb_bases: dict[str, dict[str, Any]] = field(default_factory=dict)
    kb_bases_missing: set[str] = field(default_factory=set)
    user_criteria: dict[str, dict[str, Any]] = field(default_factory=dict)
    user_criteria_missing: set[str] = field(default_factory=set)
    users: dict[str, dict[str, Any]] = field(default_factory=dict)
    users_missing: set[str] = field(default_factory=set)


class _HtmlTextExtractor(HTMLParser):
    """Extract clean readable text from ServiceNow KB HTML (call-local, P3 compliant)."""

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
                cell = _normalize_ws("".join(self._current_cell))
                self._row_cells.append(cell)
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

    def text(self) -> str:
        return "".join(self._parts)


def _normalize_ws(text: str) -> str:
    collapsed = _WS_RUN.sub(" ", text)
    collapsed = _BLANK_LINES.sub("\n\n", collapsed)
    return "\n".join(line.strip() for line in collapsed.splitlines()).strip()


def extract_html_text(html: str) -> str:
    """Convert ServiceNow KB HTML into clean structured plain text."""
    if not html:
        return ""
    parser = _HtmlTextExtractor()
    parser.feed(html)
    parser.close()
    return _normalize_ws(parser.text())


def _resolve_configured_instance_host() -> str:
    """Return the validated deployment ServiceNow host, or the safe default when unset."""
    from app.core.config import get_settings

    configured = get_settings().servicenow_instance_host
    if not configured:
        return DEFAULT_INSTANCE_HOST
    return api.validate_instance_host(configured)


def _parse_config(config: Mapping[str, object]) -> _ServiceNowConfig:
    """Validate and normalize ServiceNow source config (INV-8)."""
    from app.core.config import get_settings

    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown servicenow config keys: {', '.join(unknown)}")

    raw_host = config.get("instance_host")
    instance_host: str | None = None
    if raw_host is not None:
        instance_host = api.validate_instance_host(raw_host)
        deployed_host = get_settings().servicenow_instance_host
        if deployed_host:
            expected_host = api.validate_instance_host(deployed_host)
            if instance_host != expected_host:
                raise ConnectorConfigError(
                    f"instance_host {instance_host!r} does not match configured "
                    "SERVICENOW_INSTANCE_HOST",
                    code="instance_host_mismatch",
                )

    raw_tables = config.get("tables")
    if raw_tables is None:
        tables = DEFAULT_TABLES
    else:
        if not isinstance(raw_tables, list) or not raw_tables:
            raise ConnectorConfigError("tables must be a non-empty list of supported tables")
        seen_tables: set[str] = set()
        normalized_tables: list[str] = []
        for item in raw_tables:
            if not isinstance(item, str):
                raise ConnectorConfigError("each tables entry must be a string")
            name = item.strip()
            if name not in SUPPORTED_TABLES:
                raise ConnectorConfigError(
                    f"unsupported servicenow table {item!r}; expected one of "
                    f"{', '.join(sorted(SUPPORTED_TABLES))}"
                )
            if name not in seen_tables:
                seen_tables.add(name)
                normalized_tables.append(name)
        tables = tuple(normalized_tables)

    raw_bases = config.get("kb_base_ids")
    if raw_bases is None:
        kb_base_ids: tuple[str, ...] = ()
    else:
        if not isinstance(raw_bases, list):
            raise ConnectorConfigError("kb_base_ids must be a list of ServiceNow sys_ids")
        seen_bases: set[str] = set()
        normalized_bases: list[str] = []
        for item in raw_bases:
            if not isinstance(item, str) or not _SYS_ID_RE.fullmatch(item.strip()):
                raise ConnectorConfigError(f"invalid kb_base_ids entry {item!r}")
            cleaned = item.strip()
            if cleaned not in seen_bases:
                seen_bases.add(cleaned)
                normalized_bases.append(cleaned)
        kb_base_ids = tuple(normalized_bases)

    include_comments = config.get("include_comments", True)
    if not isinstance(include_comments, bool):
        raise ConnectorConfigError("include_comments must be a boolean")

    return _ServiceNowConfig(
        instance_host=instance_host,
        tables=tables,
        kb_base_ids=kb_base_ids,
        include_comments=include_comments,
    )


def _format_iso_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_servicenow_timestamp(value: object) -> datetime | None:
    """Parse ServiceNow UTC timestamps (``YYYY-MM-DD HH:MM:SS`` or ISO-8601)."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _format_servicenow_query_ts(iso_ts: str) -> str:
    parsed = _parse_servicenow_timestamp(iso_ts)
    if parsed is None:
        raise CursorExpiredError("servicenow cursor timestamp is unparseable")
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _encode_cursor(since_iso: str) -> str:
    return json.dumps(
        {"v": _CURSOR_VERSION, "since": since_iso},
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(cursor: str) -> str:
    """Decode and validate a ServiceNow incremental cursor; raises CursorExpiredError."""
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("servicenow cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("servicenow cursor version mismatch")
    since = parsed.get("since")
    if not isinstance(since, str) or _parse_servicenow_timestamp(since) is None:
        raise CursorExpiredError("servicenow cursor missing valid 'since' timestamp")
    return since


def _deep_link(instance_host: str, *, table: str, sys_id: str, number: str = "") -> str:
    """Construct the canonical clickable ServiceNow record deep link."""
    if table == "kb_knowledge" and number:
        return f"https://{instance_host}/kb_view.do?sysparm_article={quote(number, safe='')}"
    return (
        f"https://{instance_host}/nav_to.do?"
        f"uri={quote(table, safe='')}.do?sys_id={quote(sys_id, safe='')}"
    )


def _record_modified_at(record: Mapping[str, Any]) -> datetime | None:
    raw = api.extract_field_value(record, "sys_updated_on") or api.extract_field_value(
        record, "sys_created_on"
    )
    return _parse_servicenow_timestamp(raw)


def _is_kb_article_published(record: Mapping[str, Any]) -> bool:
    workflow_state = api.extract_field_value(record, "workflow_state").casefold()
    active = api.parse_bool_field(record, "active", default=True)
    return workflow_state == "published" and active


def _criteria_has_unexpanded_dimensions(criteria: Mapping[str, Any]) -> bool:
    """True when a ``user_criteria`` record includes unexpanded org/group/role/script fields."""
    if api.parse_bool_field(criteria, "advanced", default=False):
        return True
    if api.extract_field_value(criteria, "script"):
        return True
    for field_name in ("group", "role", "company", "department", "location"):
        if api.extract_field_value(criteria, field_name):
            return True
    return False


def _user_entry(
    user_id_or_email: str,
    *,
    role: str,
    origin: str,
    cache: _RunCache,
) -> dict[str, object] | None:
    """Resolve one user reference (sys_id or raw email) into a normalized ACL grant."""
    if _EMAIL_LIKE_RE.fullmatch(user_id_or_email):
        return {
            "type": "user",
            "role": role,
            "email": user_id_or_email,
            "active": True,
            "origin": origin,
        }
    user_row = cache.users.get(user_id_or_email)
    if user_row is None:
        return None
    email = api.extract_field_value(user_row, "email")
    if not email:
        return None
    active = api.parse_bool_field(user_row, "active", default=True)
    return {
        "type": "user",
        "role": role,
        "email": email,
        "active": active,
        "origin": origin,
    }


def _compile_can_read_criteria(
    criteria_ids: Sequence[str],
    *,
    origin: str,
    cache: _RunCache,
) -> tuple[list[dict[str, object]], bool]:
    """Convert ServiceNow ``can_read_user_criteria`` records into ``map_acl`` grants.

    Returns ``(grants, had_missing_criteria)`` — missing criteria fails closed.
    """
    grants: list[dict[str, object]] = []
    for cid in criteria_ids:
        criteria = cache.user_criteria.get(cid)
        if criteria is None:
            return [], True
        if not api.parse_bool_field(criteria, "active", default=True):
            continue
        if api.parse_bool_field(criteria, "advanced", default=False) or api.extract_field_value(
            criteria, "script"
        ):
            grants.append(
                {
                    "type": "criteria_advanced",
                    "role": "reader",
                    "active": True,
                    "origin": origin,
                }
            )
            continue

        match_all = api.parse_bool_field(criteria, "match_all", default=False)
        if match_all and _criteria_has_unexpanded_dimensions(criteria):
            # AND-semantics with unexpanded group/role/company/dept/location:
            # matching the user list alone does NOT prove the user satisfies all clauses.
            grants.append(
                {
                    "type": "criteria_unexpanded",
                    "role": "reader",
                    "active": True,
                    "origin": origin,
                }
            )
            continue

        for user_ref in api.split_csv_values(api.extract_field_value(criteria, "user")):
            entry = _user_entry(user_ref, role="reader", origin=origin, cache=cache)
            if entry is not None:
                grants.append(entry)
        for group_id in api.split_csv_values(api.extract_field_value(criteria, "group")):
            grants.append(
                {
                    "type": "group",
                    "role": "reader",
                    "group_id": group_id,
                    "active": True,
                    "origin": origin,
                }
            )
        for role_id in api.split_csv_values(api.extract_field_value(criteria, "role")):
            grants.append(
                {
                    "type": "role",
                    "role": role_id,
                    "active": True,
                    "origin": origin,
                }
            )
        for dim in ("company", "department", "location"):
            for dim_id in api.split_csv_values(api.extract_field_value(criteria, dim)):
                grants.append(
                    {
                        "type": "domain",
                        "role": "reader",
                        "domain": f"{dim}:{dim_id}",
                        "active": True,
                        "origin": origin,
                    }
                )
    return grants, False


def _compile_cannot_read_criteria(
    criteria_ids: Sequence[str],
    *,
    cache: _RunCache,
) -> tuple[list[dict[str, object]], bool]:
    """Convert ServiceNow ``cannot_read_user_criteria`` records into deny entries."""
    denies: list[dict[str, object]] = []
    for cid in criteria_ids:
        criteria = cache.user_criteria.get(cid)
        if criteria is None:
            return [], True
        if not api.parse_bool_field(criteria, "active", default=True):
            continue
        if api.parse_bool_field(criteria, "advanced", default=False) or api.extract_field_value(
            criteria, "script"
        ):
            denies.append({"type": "criteria_advanced", "active": True})
            continue
        if _criteria_has_unexpanded_dimensions(criteria):
            denies.append({"type": "group", "active": True})
            continue
        for user_ref in api.split_csv_values(api.extract_field_value(criteria, "user")):
            entry = _user_entry(user_ref, role="reader", origin="direct", cache=cache)
            if entry is not None:
                denies.append({"type": "user", "email": entry["email"], "active": True})
            else:
                # Unresolvable excluded user — cannot prove they are not a tenant user.
                denies.append({"type": "criteria_unexpanded", "active": True})
    return denies, False


def _render_kb_text(record: Mapping[str, Any], kb_base: Mapping[str, Any] | None) -> str:
    number = api.extract_field_value(record, "number")
    short_desc = api.extract_display_value(record, "short_description")
    kb_title = api.extract_display_value(kb_base, "title") if kb_base is not None else ""
    category = api.extract_display_value(record, "kb_category")
    author = api.extract_display_value(record, "author")
    updated = api.extract_field_value(record, "sys_updated_on")

    header_lines: list[str] = []
    if number:
        header_lines.append(f"Article: {number}")
    if short_desc:
        header_lines.append(f"Title: {short_desc}")
    if kb_title:
        header_lines.append(f"Knowledge Base: {kb_title}")
    if category:
        header_lines.append(f"Category: {category}")
    if author:
        header_lines.append(f"Author: {author}")
    if updated:
        header_lines.append(f"Updated: {updated}")

    body_html = api.extract_field_value(record, "text")
    wiki = api.extract_field_value(record, "wiki")
    body = extract_html_text(body_html) if body_html else _normalize_ws(wiki)

    sections = ["\n".join(header_lines)] if header_lines else []
    if body:
        sections.append(body)
    return "\n\n".join(sections).strip()


def _render_incident_text(record: Mapping[str, Any], *, include_comments: bool) -> str:
    number = api.extract_field_value(record, "number")
    short_desc = api.extract_display_value(record, "short_description")
    state = api.extract_display_value(record, "state")
    priority = api.extract_display_value(record, "priority")
    urgency = api.extract_display_value(record, "urgency")
    impact = api.extract_display_value(record, "impact")
    category = api.extract_display_value(record, "category")
    caller = api.extract_display_value(record, "caller_id")
    assigned = api.extract_display_value(record, "assigned_to")
    group = api.extract_display_value(record, "assignment_group")

    header_lines: list[str] = []
    for label, val in (
        ("Incident", number),
        ("Summary", short_desc),
        ("State", state),
        ("Priority", priority),
        ("Urgency", urgency),
        ("Impact", impact),
        ("Category", category),
        ("Caller", caller),
        ("Assigned To", assigned),
        ("Assignment Group", group),
    ):
        if val:
            header_lines.append(f"{label}: {val}")

    sections = ["\n".join(header_lines)] if header_lines else []
    description = _normalize_ws(api.extract_field_value(record, "description"))
    if description:
        sections.append(f"## Description\n{description}")
    if include_comments:
        comments = _normalize_ws(api.extract_field_value(record, "comments"))
        if comments:
            sections.append(f"## Comments\n{comments}")
    return "\n\n".join(sections).strip()


def _render_change_text(record: Mapping[str, Any], *, include_comments: bool) -> str:
    number = api.extract_field_value(record, "number")
    short_desc = api.extract_display_value(record, "short_description")
    change_type = api.extract_display_value(record, "type")
    state = api.extract_display_value(record, "state")
    risk = api.extract_display_value(record, "risk")
    priority = api.extract_display_value(record, "priority")
    requested_by = api.extract_display_value(record, "requested_by")
    assigned = api.extract_display_value(record, "assigned_to")
    group = api.extract_display_value(record, "assignment_group")

    header_lines: list[str] = []
    for label, val in (
        ("Change Request", number),
        ("Summary", short_desc),
        ("Type", change_type),
        ("State", state),
        ("Risk", risk),
        ("Priority", priority),
        ("Requested By", requested_by),
        ("Assigned To", assigned),
        ("Assignment Group", group),
    ):
        if val:
            header_lines.append(f"{label}: {val}")

    sections = ["\n".join(header_lines)] if header_lines else []
    for heading, field_name in (
        ("Description", "description"),
        ("Justification", "justification"),
        ("Implementation Plan", "implementation_plan"),
        ("Backout Plan", "backout_plan"),
        ("Test Plan", "test_plan"),
    ):
        value = _normalize_ws(api.extract_field_value(record, field_name))
        if value:
            sections.append(f"## {heading}\n{value}")
    if include_comments:
        comments = _normalize_ws(api.extract_field_value(record, "comments"))
        if comments:
            sections.append(f"## Comments\n{comments}")
    return "\n\n".join(sections).strip()


def _record_title(record: Mapping[str, Any], *, fallback_prefix: str, sys_id: str) -> str:
    number = api.extract_field_value(record, "number")
    short_desc = api.extract_display_value(record, "short_description")
    if number and short_desc:
        return f"{number}: {short_desc}"
    if short_desc:
        return short_desc
    if number:
        return number
    return f"{fallback_prefix} {sys_id}"


@dataclass(frozen=True, eq=False, repr=False)
class ServiceNowConnector:
    """Managed read-only ServiceNow connector (ADR-0019, Issue #1158)."""

    name = "servicenow"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalize ServiceNow source config (INV-8)."""
        parsed = _parse_config(config)
        out: dict[str, object] = {
            "tables": list(parsed.tables),
            "include_comments": parsed.include_comments,
        }
        if parsed.instance_host is not None:
            out["instance_host"] = parsed.instance_host
        if parsed.kb_base_ids:
            out["kb_base_ids"] = list(parsed.kb_base_ids)
        return out

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """ServiceNow OAuth 2.0 endpoints pinned to the configured instance host."""
        from app.core.config import get_settings

        host = _resolve_configured_instance_host()
        return OAuthSpec(
            authorize_url=f"https://{host}/oauth_auth.do",
            token_url=f"https://{host}/oauth_token.do",
            scopes=("useraccount",),
            client_id=get_settings().servicenow_oauth_client_id,
            client_secret=get_settings().servicenow_oauth_client_secret,
            allowed_hosts=(host,),
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange ServiceNow identity probe via ``sys_user``."""
        host = _resolve_configured_instance_host()
        return await api.fetch_me_email(http, instance_host=host)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed KB user-criteria and incident/change ACL mirroring."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe (``sys_user``); reports faults, never raises."""
        try:
            cfg = _parse_config(source.config)
            host = cfg.instance_host or _resolve_configured_instance_host()
            email = await api.fetch_me_email(run.http, instance_host=host)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of configured ServiceNow tables (ADR-0019 §3)."""
        cfg = _parse_config(source.config)
        host = cfg.instance_host or _resolve_configured_instance_host()
        ctx = run.acl_context
        cache = _RunCache()

        # 1. Capture baseline timestamp BEFORE enumeration begins.
        baseline_ts = _format_iso_utc(datetime.now(UTC))
        baseline_cursor = _encode_cursor(baseline_ts)

        docs: list[FetchedDoc] = []
        skipped = 0

        if "kb_knowledge" in cfg.tables:
            kb_docs, kb_skipped = await cls._sync_kb_articles(
                run.http, host=host, cfg=cfg, ctx=ctx, cache=cache
            )
            docs.extend(kb_docs)
            skipped += kb_skipped

        if "incident" in cfg.tables:
            inc_docs, inc_skipped = await cls._sync_incidents(
                run.http, host=host, cfg=cfg, ctx=ctx, cache=cache
            )
            docs.extend(inc_docs)
            skipped += inc_skipped

        if "change_request" in cfg.tables:
            chg_docs, chg_skipped = await cls._sync_change_requests(
                run.http, host=host, cfg=cfg, ctx=ctx, cache=cache
            )
            docs.extend(chg_docs)
            skipped += chg_skipped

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
        """Incremental ``sys_updated_on`` + ``sys_audit_delete`` replay (ADR-0019 §3).

        Handles:

        * deleted records via ``sys_audit_delete`` → ``deleted_external_ids``;
        * retired/outdated/inactive KB articles → ``deleted_external_ids``;
        * KB-base or ``user_criteria`` changes → ``stale_scope_ids`` +
          budget-bounded article re-examination (cascades);
        * enumeration failure, budget exhaustion, missing metadata, or unreadable
          ACL dependencies → ``PageIntegrity.INCOMPLETE`` (fail closed);
        * malformed or HTTP-410 cursor → :class:`CursorExpiredError` before any
          page is yielded.
        """
        cfg = _parse_config(source.config)
        host = cfg.instance_host or _resolve_configured_instance_host()
        since_iso = _decode_cursor(cursor)
        since_sn = _format_servicenow_query_ts(since_iso)
        ctx = run.acl_context
        cache = _RunCache()

        high_water = since_iso
        upserts: list[FetchedDoc] = []
        emitted_ids: set[str] = set()
        deleted: set[str] = set()
        stale_scopes: set[str] = set()
        incomplete = False
        refetch_budget = _CASCADE_REFETCH_BUDGET

        # 1. Reconcile explicit deletions from sys_audit_delete.
        delete_query = (
            f"tablenameIN{','.join(cfg.tables)}^sys_created_on>={since_sn}^ORDERBYsys_created_on"
        )
        delete_rows = await api.list_all_table_records(
            run.http,
            instance_host=host,
            table="sys_audit_delete",
            query=delete_query,
            fields=api.SYS_AUDIT_DELETE_FIELDS,
        )
        for row in delete_rows:
            table_name = api.extract_field_value(row, "tablename")
            doc_key = api.extract_field_value(row, "documentkey")
            if table_name not in cfg.tables or not doc_key:
                incomplete = True
                continue
            ext_id = f"{table_name}:{doc_key}"
            deleted.add(ext_id)
            stale_scopes.add(ext_id)
            ts = _record_modified_at(row)
            if ts is not None:
                iso = _format_iso_utc(ts)
                if iso > high_water:
                    high_water = iso

        # 2. Incremental KB knowledge + KB-base / user-criteria cascades.
        if "kb_knowledge" in cfg.tables:
            (
                kb_upserts,
                kb_deleted,
                kb_stale,
                kb_hw,
                kb_incomplete,
                refetch_budget,
            ) = await cls._replay_kb_changes(
                run.http,
                host=host,
                cfg=cfg,
                since_sn=since_sn,
                high_water=high_water,
                ctx=ctx,
                cache=cache,
                emitted_ids=emitted_ids,
                budget=refetch_budget,
            )
            upserts.extend(kb_upserts)
            deleted |= kb_deleted
            stale_scopes |= kb_stale
            high_water = kb_hw
            if kb_incomplete:
                incomplete = True

        # 3. Incremental incidents.
        if "incident" in cfg.tables:
            inc_upserts, inc_hw, inc_incomplete = await cls._replay_ticket_table(
                run.http,
                host=host,
                table="incident",
                fields=api.INCIDENT_FIELDS,
                since_sn=since_sn,
                high_water=high_water,
                cfg=cfg,
                ctx=ctx,
                cache=cache,
            )
            upserts.extend(inc_upserts)
            high_water = inc_hw
            if inc_incomplete:
                incomplete = True

        # 4. Incremental change requests.
        if "change_request" in cfg.tables:
            chg_upserts, chg_hw, chg_incomplete = await cls._replay_ticket_table(
                run.http,
                host=host,
                table="change_request",
                fields=api.CHANGE_REQUEST_FIELDS,
                since_sn=since_sn,
                high_water=high_water,
                cfg=cfg,
                ctx=ctx,
                cache=cache,
            )
            upserts.extend(chg_upserts)
            high_water = chg_hw
            if chg_incomplete:
                incomplete = True

        yield SyncPage(
            upserts=tuple(upserts),
            deleted_external_ids=frozenset(deleted),
            next_cursor=_encode_cursor(high_water),
            stale_scope_ids=frozenset(stale_scopes),
            integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
        )

    # --- table sync helpers --------------------------------------------------

    @classmethod
    async def _sync_kb_articles(
        cls,
        http: httpx.AsyncClient,
        *,
        host: str,
        cfg: _ServiceNowConfig,
        ctx: AclMappingContext | None,
        cache: _RunCache,
    ) -> tuple[list[FetchedDoc], int]:
        bases = await api.fetch_kb_bases(http, instance_host=host, kb_base_ids=cfg.kb_base_ids)
        cache.kb_bases.update(bases)

        query = "workflow_state=published^active=true"
        if cfg.kb_base_ids:
            query = f"{query}^kb_knowledge_baseIN{','.join(cfg.kb_base_ids)}"

        articles = await api.list_all_table_records(
            http,
            instance_host=host,
            table="kb_knowledge",
            query=query,
            fields=api.KB_ARTICLE_FIELDS,
        )
        return await cls._materialize_kb_articles(
            http, host=host, articles=articles, ctx=ctx, cache=cache
        )

    @classmethod
    async def _sync_incidents(
        cls,
        http: httpx.AsyncClient,
        *,
        host: str,
        cfg: _ServiceNowConfig,
        ctx: AclMappingContext | None,
        cache: _RunCache,
    ) -> tuple[list[FetchedDoc], int]:
        rows = await api.list_all_table_records(
            http,
            instance_host=host,
            table="incident",
            fields=api.INCIDENT_FIELDS,
        )
        return await cls._materialize_tickets(
            http, host=host, table="incident", rows=rows, cfg=cfg, ctx=ctx, cache=cache
        )

    @classmethod
    async def _sync_change_requests(
        cls,
        http: httpx.AsyncClient,
        *,
        host: str,
        cfg: _ServiceNowConfig,
        ctx: AclMappingContext | None,
        cache: _RunCache,
    ) -> tuple[list[FetchedDoc], int]:
        rows = await api.list_all_table_records(
            http,
            instance_host=host,
            table="change_request",
            fields=api.CHANGE_REQUEST_FIELDS,
        )
        return await cls._materialize_tickets(
            http, host=host, table="change_request", rows=rows, cfg=cfg, ctx=ctx, cache=cache
        )

    # --- incremental replay helpers ------------------------------------------

    @classmethod
    async def _replay_kb_changes(
        cls,
        http: httpx.AsyncClient,
        *,
        host: str,
        cfg: _ServiceNowConfig,
        since_sn: str,
        high_water: str,
        ctx: AclMappingContext | None,
        cache: _RunCache,
        emitted_ids: set[str],
        budget: int,
    ) -> tuple[list[FetchedDoc], set[str], set[str], str, bool, int]:
        upserts: list[FetchedDoc] = []
        deleted: set[str] = set()
        stale_scopes: set[str] = set()
        incomplete = False

        # Detect changed KB bases (container-level ACL cascade).
        base_query = f"sys_updated_on>={since_sn}^ORDERBYsys_updated_on"
        if cfg.kb_base_ids:
            base_query = f"sys_idIN{','.join(cfg.kb_base_ids)}^{base_query}"
        changed_bases = await api.list_all_table_records(
            http,
            instance_host=host,
            table="kb_knowledge_base",
            query=base_query,
            fields=api.KB_BASE_FIELDS,
        )
        cascade_base_ids: list[str] = []
        for base in changed_bases:
            kb_id = api.extract_field_value(base, "sys_id")
            if not kb_id:
                incomplete = True
                continue
            cache.kb_bases[kb_id] = base
            stale_scopes.add(f"kb_base:{kb_id}")
            cascade_base_ids.append(kb_id)
            ts = _record_modified_at(base)
            if ts is not None:
                iso = _format_iso_utc(ts)
                if iso > high_water:
                    high_water = iso

        # Detect changed user_criteria (criteria-level ACL cascade).
        changed_criteria = await api.list_all_table_records(
            http,
            instance_host=host,
            table="user_criteria",
            query=f"sys_updated_on>={since_sn}^ORDERBYsys_updated_on",
            fields=api.USER_CRITERIA_FIELDS,
        )
        cascade_criteria_ids: list[str] = []
        for crit in changed_criteria:
            cid = api.extract_field_value(crit, "sys_id")
            if not cid:
                incomplete = True
                continue
            cache.user_criteria[cid] = crit
            stale_scopes.add(f"user_criteria:{cid}")
            cascade_criteria_ids.append(cid)
            ts = _record_modified_at(crit)
            if ts is not None:
                iso = _format_iso_utc(ts)
                if iso > high_water:
                    high_water = iso

        # Direct KB article updates since cursor.
        art_query = f"sys_updated_on>={since_sn}^ORDERBYsys_updated_on"
        if cfg.kb_base_ids:
            art_query = f"kb_knowledge_baseIN{','.join(cfg.kb_base_ids)}^{art_query}"
        changed_articles = await api.list_all_table_records(
            http,
            instance_host=host,
            table="kb_knowledge",
            query=art_query,
            fields=api.KB_ARTICLE_FIELDS,
        )

        live_articles: list[dict[str, Any]] = []
        for art in changed_articles:
            sys_id = api.extract_field_value(art, "sys_id")
            if not sys_id:
                incomplete = True
                continue
            ts = _record_modified_at(art)
            if ts is not None:
                iso = _format_iso_utc(ts)
                if iso > high_water:
                    high_water = iso
            if (
                not api.extract_field_value(art, "short_description")
                and not api.extract_field_value(art, "number")
                and not api.extract_field_value(art, "workflow_state")
                and not api.extract_field_value(art, "text")
            ):
                incomplete = True
                continue
            if not _is_kb_article_published(art):
                ext_id = f"kb_knowledge:{sys_id}"
                deleted.add(ext_id)
                stale_scopes.add(ext_id)
                continue
            live_articles.append(art)

        if live_articles:
            built, skipped = await cls._materialize_kb_articles(
                http, host=host, articles=live_articles, ctx=ctx, cache=cache
            )
            if skipped:
                incomplete = True
            for doc in built:
                if doc.external_id is not None:
                    emitted_ids.add(doc.external_id)
                upserts.append(doc)

        # Cascade re-examination for changed KB bases and changed user_criteria.
        cascade_articles: list[dict[str, Any]] = []
        for kb_id in cascade_base_ids:
            try:
                descendants = await api.list_all_table_records(
                    http,
                    instance_host=host,
                    table="kb_knowledge",
                    query=f"kb_knowledge_base={kb_id}^workflow_state=published^active=true",
                    fields=api.KB_ARTICLE_FIELDS,
                )
            except ConnectorError:
                incomplete = True
                continue
            cascade_articles.extend(descendants)

        for cid in cascade_criteria_ids:
            crit_query = (
                f"workflow_state=published^active=true^"
                f"can_read_user_criteriaLIKE{cid}^ORcannot_read_user_criteriaLIKE{cid}"
            )
            try:
                descendants = await api.list_all_table_records(
                    http,
                    instance_host=host,
                    table="kb_knowledge",
                    query=crit_query,
                    fields=api.KB_ARTICLE_FIELDS,
                )
            except ConnectorError:
                incomplete = True
                continue
            cascade_articles.extend(descendants)

        if cascade_articles:
            pending: list[dict[str, Any]] = []
            seen_pending: set[str] = set()
            for art in cascade_articles:
                sys_id = api.extract_field_value(art, "sys_id")
                if not sys_id:
                    incomplete = True
                    continue
                ext_id = f"kb_knowledge:{sys_id}"
                if ext_id in emitted_ids or ext_id in seen_pending:
                    continue
                if len(pending) >= budget:
                    incomplete = True
                    break
                seen_pending.add(ext_id)
                pending.append(art)

            if pending:
                budget -= len(pending)
                built, skipped = await cls._materialize_kb_articles(
                    http, host=host, articles=pending, ctx=ctx, cache=cache
                )
                if skipped:
                    incomplete = True
                for doc in built:
                    if doc.external_id is not None:
                        emitted_ids.add(doc.external_id)
                    upserts.append(doc)

        return upserts, deleted, stale_scopes, high_water, incomplete, budget

    @classmethod
    async def _replay_ticket_table(
        cls,
        http: httpx.AsyncClient,
        *,
        host: str,
        table: str,
        fields: str,
        since_sn: str,
        high_water: str,
        cfg: _ServiceNowConfig,
        ctx: AclMappingContext | None,
        cache: _RunCache,
    ) -> tuple[list[FetchedDoc], str, bool]:
        incomplete = False
        rows = await api.list_all_table_records(
            http,
            instance_host=host,
            table=table,
            query=f"sys_updated_on>={since_sn}^ORDERBYsys_updated_on",
            fields=fields,
        )
        live_rows: list[dict[str, Any]] = []
        for row in rows:
            sys_id = api.extract_field_value(row, "sys_id")
            if not sys_id:
                incomplete = True
                continue
            ts = _record_modified_at(row)
            if ts is not None:
                iso = _format_iso_utc(ts)
                if iso > high_water:
                    high_water = iso
            if (
                not api.extract_field_value(row, "short_description")
                and not api.extract_field_value(row, "number")
                and not api.extract_field_value(row, "description")
            ):
                incomplete = True
                continue
            live_rows.append(row)

        if not live_rows:
            return [], high_water, incomplete

        docs, skipped = await cls._materialize_tickets(
            http, host=host, table=table, rows=live_rows, cfg=cfg, ctx=ctx, cache=cache
        )
        if skipped:
            incomplete = True
        return docs, high_water, incomplete

    # --- materialization + ACL dependency loading ----------------------------

    @classmethod
    async def _ensure_kb_bases(
        cls,
        http: httpx.AsyncClient,
        *,
        host: str,
        base_ids: Sequence[str],
        cache: _RunCache,
    ) -> None:
        needed = [
            bid
            for bid in dict.fromkeys(base_ids)
            if bid and bid not in cache.kb_bases and bid not in cache.kb_bases_missing
        ]
        if not needed:
            return
        fetched = await api.fetch_records_by_sys_ids(
            http,
            instance_host=host,
            table="kb_knowledge_base",
            sys_ids=needed,
            fields=api.KB_BASE_FIELDS,
        )
        cache.kb_bases.update(fetched)
        for bid in needed:
            if bid not in fetched:
                cache.kb_bases_missing.add(bid)

    @classmethod
    async def _ensure_user_criteria(
        cls,
        http: httpx.AsyncClient,
        *,
        host: str,
        criteria_ids: Sequence[str],
        cache: _RunCache,
    ) -> None:
        needed = [
            cid
            for cid in dict.fromkeys(criteria_ids)
            if cid and cid not in cache.user_criteria and cid not in cache.user_criteria_missing
        ]
        if not needed:
            return
        fetched = await api.fetch_records_by_sys_ids(
            http,
            instance_host=host,
            table="user_criteria",
            sys_ids=needed,
            fields=api.USER_CRITERIA_FIELDS,
        )
        cache.user_criteria.update(fetched)
        for cid in needed:
            if cid not in fetched:
                cache.user_criteria_missing.add(cid)

    @classmethod
    async def _ensure_users(
        cls,
        http: httpx.AsyncClient,
        *,
        host: str,
        user_ids: Sequence[str],
        cache: _RunCache,
    ) -> None:
        needed = [
            uid
            for uid in dict.fromkeys(user_ids)
            if uid
            and not _EMAIL_LIKE_RE.fullmatch(uid)
            and uid not in cache.users
            and uid not in cache.users_missing
        ]
        if not needed:
            return
        fetched = await api.fetch_records_by_sys_ids(
            http,
            instance_host=host,
            table="sys_user",
            sys_ids=needed,
            fields=api.SYS_USER_FIELDS,
        )
        cache.users.update(fetched)
        for uid in needed:
            if uid not in fetched:
                cache.users_missing.add(uid)

    @classmethod
    async def _materialize_kb_articles(
        cls,
        http: httpx.AsyncClient,
        *,
        host: str,
        articles: Sequence[Mapping[str, Any]],
        ctx: AclMappingContext | None,
        cache: _RunCache,
    ) -> tuple[list[FetchedDoc], int]:
        if not articles:
            return [], 0

        # 1. Load missing KB bases referenced by this batch.
        kb_ids = [
            api.extract_field_value(art, "kb_knowledge_base")
            for art in articles
            if api.extract_field_value(art, "kb_knowledge_base")
        ]
        try:
            await cls._ensure_kb_bases(http, host=host, base_ids=kb_ids, cache=cache)
        except ConnectorError:
            get_logger(__name__).warning("servicenow_kb_base_fetch_failed", count=len(kb_ids))
            return [], len(articles)

        # 2. Collect all user_criteria sys_ids across articles and their KB bases.
        criteria_ids: list[str] = []
        for art in articles:
            criteria_ids.extend(
                api.split_csv_values(api.extract_field_value(art, "can_read_user_criteria"))
            )
            criteria_ids.extend(
                api.split_csv_values(api.extract_field_value(art, "cannot_read_user_criteria"))
            )
            kb_id = api.extract_field_value(art, "kb_knowledge_base")
            base = cache.kb_bases.get(kb_id) if kb_id else None
            if base is not None:
                criteria_ids.extend(
                    api.split_csv_values(api.extract_field_value(base, "can_read_user_criteria"))
                )
                criteria_ids.extend(
                    api.split_csv_values(api.extract_field_value(base, "cannot_read_user_criteria"))
                )
        try:
            await cls._ensure_user_criteria(http, host=host, criteria_ids=criteria_ids, cache=cache)
        except ConnectorError:
            get_logger(__name__).warning(
                "servicenow_user_criteria_fetch_failed", count=len(criteria_ids)
            )
            return [], len(articles)

        # 3. Collect all user sys_ids referenced by the loaded criteria & KB bases.
        user_ids: list[str] = []
        for cid in dict.fromkeys(criteria_ids):
            crit = cache.user_criteria.get(cid)
            if crit is not None:
                user_ids.extend(api.split_csv_values(api.extract_field_value(crit, "user")))
        for art in articles:
            author = api.extract_field_value(art, "author")
            if author:
                user_ids.append(author)
        try:
            await cls._ensure_users(http, host=host, user_ids=user_ids, cache=cache)
        except ConnectorError:
            get_logger(__name__).warning("servicenow_user_lookup_failed", count=len(user_ids))
            return [], len(articles)

        docs: list[FetchedDoc] = []
        skipped = 0
        for art in articles:
            try:
                doc = cls._build_kb_doc(art, host=host, ctx=ctx, cache=cache)
            except _AclUnavailable:
                skipped += 1
                continue
            if doc is not None:
                docs.append(doc)
        return docs, skipped

    @classmethod
    def _build_kb_doc(
        cls,
        article: Mapping[str, Any],
        *,
        host: str,
        ctx: AclMappingContext | None,
        cache: _RunCache,
    ) -> FetchedDoc | None:
        sys_id = api.extract_field_value(article, "sys_id")
        if not sys_id:
            return None

        kb_id = api.extract_field_value(article, "kb_knowledge_base")
        kb_base: dict[str, Any] | None = None
        if kb_id:
            kb_base = cache.kb_bases.get(kb_id)
            if kb_base is None:
                raise _AclUnavailable(f"missing kb_knowledge_base {kb_id}")

        art_can = api.split_csv_values(api.extract_field_value(article, "can_read_user_criteria"))
        art_cannot = api.split_csv_values(
            api.extract_field_value(article, "cannot_read_user_criteria")
        )
        base_can = (
            api.split_csv_values(api.extract_field_value(kb_base, "can_read_user_criteria"))
            if kb_base is not None
            else ()
        )
        base_cannot = (
            api.split_csv_values(api.extract_field_value(kb_base, "cannot_read_user_criteria"))
            if kb_base is not None
            else ()
        )

        # Build grants + deny rules.
        grants: list[dict[str, object]] = []
        direct_only = bool(art_can)
        if art_can:
            direct_grants, missing = _compile_can_read_criteria(
                art_can, origin="direct", cache=cache
            )
            if missing:
                raise _AclUnavailable("missing article can_read_user_criteria")
            grants.extend(direct_grants)

        if base_can:
            inherited_grants, missing = _compile_can_read_criteria(
                base_can, origin="inherited", cache=cache
            )
            if missing:
                raise _AclUnavailable("missing kb_base can_read_user_criteria")
            grants.extend(inherited_grants)

        all_cannot_ids = tuple(dict.fromkeys((*art_cannot, *base_cannot)))
        cannot_read, missing_deny = _compile_cannot_read_criteria(all_cannot_ids, cache=cache)
        if missing_deny:
            raise _AclUnavailable("missing cannot_read_user_criteria")

        # Published KB article in an active KB with NO can_read criteria and NO
        # cannot_read criteria is readable by all authenticated instance users.
        base_active = (
            api.parse_bool_field(kb_base, "active", default=True) if kb_base is not None else True
        )
        if not art_can and not base_can and not cannot_read and base_active:
            grants.append(
                {
                    "type": "public",
                    "role": "reader",
                    "active": True,
                    "origin": "inherited",
                }
            )

        acl_raw: dict[str, object] = {
            "record_type": "kb_knowledge",
            "active": _is_kb_article_published(article) and base_active,
            "direct_only": direct_only,
            "grants": grants,
            "cannot_read": cannot_read,
        }
        principals = cls.map_acl(acl_raw, ctx) if ctx is not None else frozenset()

        scopes: set[str] = {f"kb_knowledge:{sys_id}"}
        if kb_id:
            scopes.add(f"kb_base:{kb_id}")
        for cid in (*art_can, *base_can, *all_cannot_ids):
            scopes.add(f"user_criteria:{cid}")

        number = api.extract_field_value(article, "number")
        text = _render_kb_text(article, kb_base)
        if not text:
            return None

        return FetchedDoc(
            title=_record_title(article, fallback_prefix="KB Article", sys_id=sys_id),
            text=text,
            url=_deep_link(host, table="kb_knowledge", sys_id=sys_id, number=number),
            external_id=f"kb_knowledge:{sys_id}",
            modified_at=_record_modified_at(article),
            acl=SourceAcl(principals=principals, scope_ids=frozenset(scopes)),
        )

    @classmethod
    async def _materialize_tickets(
        cls,
        http: httpx.AsyncClient,
        *,
        host: str,
        table: str,
        rows: Sequence[Mapping[str, Any]],
        cfg: _ServiceNowConfig,
        ctx: AclMappingContext | None,
        cache: _RunCache,
    ) -> tuple[list[FetchedDoc], int]:
        if not rows:
            return [], 0

        requester_field = "caller_id" if table == "incident" else "requested_by"
        user_ids: list[str] = []
        for row in rows:
            for field_name in (requester_field, "assigned_to", "opened_by"):
                val = api.extract_field_value(row, field_name)
                if val:
                    user_ids.append(val)
            user_ids.extend(api.split_csv_values(api.extract_field_value(row, "watch_list")))

        try:
            await cls._ensure_users(http, host=host, user_ids=user_ids, cache=cache)
        except ConnectorError:
            get_logger(__name__).warning("servicenow_ticket_user_lookup_failed", table=table)
            return [], len(rows)

        docs: list[FetchedDoc] = []
        for row in rows:
            sys_id = api.extract_field_value(row, "sys_id")
            if not sys_id:
                continue
            doc = cls._build_ticket_doc(
                row,
                host=host,
                table=table,
                requester_field=requester_field,
                include_comments=cfg.include_comments,
                ctx=ctx,
                cache=cache,
            )
            if doc is not None:
                docs.append(doc)
        return docs, 0

    @classmethod
    def _build_ticket_doc(
        cls,
        row: Mapping[str, Any],
        *,
        host: str,
        table: str,
        requester_field: str,
        include_comments: bool,
        ctx: AclMappingContext | None,
        cache: _RunCache,
    ) -> FetchedDoc | None:
        sys_id = api.extract_field_value(row, "sys_id")
        if not sys_id:
            return None

        grants: list[dict[str, object]] = []
        requester_role = "caller" if table == "incident" else "requested_by"
        for field_name, role_name in (
            (requester_field, requester_role),
            ("assigned_to", "assigned_to"),
            ("opened_by", "opened_by"),
        ):
            ref = api.extract_field_value(row, field_name)
            if ref:
                entry = _user_entry(ref, role=role_name, origin="direct", cache=cache)
                if entry is not None:
                    grants.append(entry)

        for watcher in api.split_csv_values(api.extract_field_value(row, "watch_list")):
            entry = _user_entry(watcher, role="watch_list", origin="direct", cache=cache)
            if entry is not None:
                grants.append(entry)

        group_id = api.extract_field_value(row, "assignment_group")
        if group_id:
            grants.append(
                {
                    "type": "group",
                    "role": "assigned_to",
                    "group_id": group_id,
                    "active": True,
                    "origin": "direct",
                }
            )

        acl_raw: dict[str, object] = {
            "record_type": table,
            "active": True,
            "direct_only": False,
            "grants": grants,
            "cannot_read": [],
        }
        principals = cls.map_acl(acl_raw, ctx) if ctx is not None else frozenset()

        scopes: set[str] = {f"{table}:{sys_id}"}
        if group_id:
            scopes.add(f"group:{group_id}")

        text = (
            _render_incident_text(row, include_comments=include_comments)
            if table == "incident"
            else _render_change_text(row, include_comments=include_comments)
        )
        if not text:
            return None

        prefix = "Incident" if table == "incident" else "Change Request"
        return FetchedDoc(
            title=_record_title(row, fallback_prefix=prefix, sys_id=sys_id),
            text=text,
            url=_deep_link(host, table=table, sys_id=sys_id),
            external_id=f"{table}:{sys_id}",
            modified_at=_record_modified_at(row),
            acl=SourceAcl(principals=principals, scope_ids=frozenset(scopes)),
        )


__all__ = (
    "DEFAULT_INSTANCE_HOST",
    "DEFAULT_TABLES",
    "SUPPORTED_TABLES",
    "ServiceNowConnector",
    "extract_html_text",
)
