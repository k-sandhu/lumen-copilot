"""The Intercom connector — read-only sync, team-inbox ACL mirroring & incremental sync.

Issue #1159, ADR-0019 §2/§3/§4/§5. The single module boundary that talks to
Intercom (ADR-0004): plain httpx against Intercom REST API v2.11 over the
framework's guarded, authenticated ``run.http`` — no vendor SDK, no
vault/DB/config-secret access from connector code.

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Intercom OAuth 2.0 endpoints + pinned host set
  (``app.intercom.com``, ``api.intercom.io``);
* ``fetch_account_email(http)`` — post-exchange identity probe (``GET /me``);
* ``sync(source, run)`` — full read-only enumeration of conversations (with
  parts and internal notes), tickets, and Help Center articles with Intercom
  deep links; baseline ``updated_at`` cursor captured **before** enumeration
  begins;
* ``fetch_changes(source, cursor, run)`` — ``updated_at`` search cursor replay
  yielding atomic :class:`SyncPage`\\ s with closed/deleted reconciliation and
  team-inbox ACL cascade invalidation (``stale_scope_ids`` + budget-bounded
  descendant re-examination; unprovable states emit ``PageIntegrity.INCOMPLETE``);
* ``map_acl(raw, ctx)`` — pure, fail-closed ACL mapper distinguishing public
  Help Center articles from restricted team-inbox conversations, internal notes,
  and tickets (:mod:`app.connectors.intercom.acl`).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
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
from app.connectors.intercom import api
from app.connectors.intercom.acl import (
    build_article_acl_payload,
    build_team_inbox_acl_payload,
)
from app.connectors.intercom.acl import (
    map_acl as _map_acl_impl,
)
from app.connectors.oauth import OAuthSpec
from app.core.logging import get_logger
from app.domain.entities import Source

# Cursor prefix & schema version.
_CURSOR_PREFIX = "intercom-v1:"
_CURSOR_VERSION = 1

# Validation patterns preventing path traversal or malformed IDs.
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Whitespace normalization for extracted HTML bodies.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Allowed top-level keys in user-supplied config (closed set, INV-8).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "app_id",
        "team_ids",
        "include_conversations",
        "include_tickets",
        "include_articles",
        "include_notes",
        "include_closed",
        "collection_id",
    }
)

# States representing deleted/removed conversations or tickets.
_DELETED_STATES = frozenset({"deleted", "archived", "trashed", "spam"})
_CLOSED_TICKET_STATES = frozenset({"resolved", "closed"})

# Tags whose contents are never readable prose in Intercom HTML bodies.
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_HEADING_LEVELS = MappingProxyType({"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6})
_BLOCK_TAGS = frozenset({"p", "div", "br", "section", "article", "blockquote", "pre", "hr"})

# Per-run descendant re-examination cap on a team-inbox ACL cascade (ADR-0019 §3).
# More descendants than this ⇒ PageIntegrity.INCOMPLETE (fail closed).
_CASCADE_REFETCH_BUDGET = 200
_TITLE_SNIPPET_MAX_CHARS = 96


@dataclass(frozen=True, slots=True)
class _IntercomConfig:
    """Parsed, validated Intercom source configuration."""

    app_id: str | None
    team_ids: tuple[str, ...]
    include_conversations: bool
    include_tickets: bool
    include_articles: bool
    include_notes: bool
    include_closed: bool
    collection_id: str | None

    def allows_team_id(self, team_id: str | None) -> bool:
        if not self.team_ids:
            return True
        if team_id is None:
            return False
        return team_id in self.team_ids


@dataclass(frozen=True, slots=True)
class _ParsedCursor:
    """Decoded Intercom incremental sync cursor."""

    updated_at: int
    team_hashes: Mapping[str, str]
    article_ids: frozenset[str]


@dataclass(frozen=True, slots=True)
class _WorkspaceDirectory:
    """Call-local snapshot of Intercom workspace admins, teams, and ACL hashes."""

    app_id: str
    admins_by_id: Mapping[str, Mapping[str, Any]]
    teams_by_id: Mapping[str, Mapping[str, Any]]
    team_hashes: Mapping[str, str]


class _HtmlTextExtractor(HTMLParser):
    """Extract readable plain text from Intercom HTML message/article bodies.

    Call-local instance (P3 compliant). Strips non-content tags and preserves
    headings, list items, and paragraph breaks.
    """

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
        if self._skip_depth > 0:
            return
        self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def _normalize_ws(text: str) -> str:
    collapsed = _WS_RUN.sub(" ", text)
    collapsed = _BLANK_LINES.sub("\n\n", collapsed)
    return "\n".join(line.strip() for line in collapsed.splitlines()).strip()


def extract_html_text(html: object) -> str:
    """Convert Intercom HTML body into clean structured plain text."""
    if not isinstance(html, str) or not html.strip():
        return ""
    parser = _HtmlTextExtractor()
    parser.feed(html)
    parser.close()
    return _normalize_ws(parser.text())


def _coerce_id(value: object) -> str | None:
    """Coerce an Intercom string/int ID to a non-empty string, or ``None``."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        trimmed = value.strip()
        return trimmed if trimmed else None
    return None


def _parse_epoch(value: object) -> datetime | None:
    """Parse an Intercom Unix epoch timestamp (int/float/numeric str) to UTC."""
    if isinstance(value, bool) or value is None:
        return None
    seconds: float | None = None
    if isinstance(value, int | float):
        seconds = float(value)
    elif isinstance(value, str) and value.strip():
        try:
            seconds = float(value.strip())
        except ValueError:
            try:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    return parsed.replace(tzinfo=UTC)
                return parsed.astimezone(UTC)
            except ValueError:
                return None
    if seconds is None or seconds < 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _epoch_int(value: object) -> int | None:
    dt = _parse_epoch(value)
    return int(dt.timestamp()) if dt is not None else None


def _acl_hash(principals: frozenset[str]) -> str:
    """Stable short digest of a team inbox's mirrored principal set."""
    canonical = "\n".join(sorted(principals))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _encode_cursor(
    *,
    updated_at: int,
    team_hashes: Mapping[str, str],
    article_ids: Sequence[str] | frozenset[str] = (),
) -> str:
    payload = {
        "v": _CURSOR_VERSION,
        "updated_at": int(updated_at),
        "team_hashes": {str(k): str(v) for k, v in sorted(team_hashes.items())},
        "article_ids": sorted({str(aid) for aid in article_ids if str(aid)}),
    }
    return f"{_CURSOR_PREFIX}{json.dumps(payload, separators=(',', ':'), sort_keys=True)}"


def _decode_cursor(cursor: str) -> _ParsedCursor:
    """Validate and decode an Intercom incremental cursor (fail closed)."""
    if not isinstance(cursor, str) or not cursor.startswith(_CURSOR_PREFIX):
        raise CursorExpiredError("invalid or unrecognized intercom sync cursor")
    raw_json = cursor[len(_CURSOR_PREFIX) :]
    try:
        parsed = json.loads(raw_json)
    except ValueError as exc:
        raise CursorExpiredError("intercom sync cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("intercom sync cursor version mismatch")
    updated_at = parsed.get("updated_at")
    if isinstance(updated_at, bool) or not isinstance(updated_at, int) or updated_at < 0:
        raise CursorExpiredError("intercom sync cursor missing valid updated_at")
    raw_hashes = parsed.get("team_hashes")
    if not isinstance(raw_hashes, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw_hashes.items()
    ):
        raise CursorExpiredError("intercom sync cursor missing valid team_hashes")
    raw_articles = parsed.get("article_ids", [])
    if not isinstance(raw_articles, list) or not all(isinstance(a, str) for a in raw_articles):
        raise CursorExpiredError("intercom sync cursor has malformed article_ids")
    return _ParsedCursor(
        updated_at=updated_at,
        team_hashes=dict(raw_hashes),
        article_ids=frozenset(raw_articles),
    )


def _effective_acl_ctx(ctx: AclMappingContext | None) -> AclMappingContext:
    """Fail closed without an identity snapshot (allocated per call, P3-safe)."""
    if ctx is not None:
        return ctx
    return AclMappingContext(
        email_to_user_id=MappingProxyType({}),
        evaluated_at=datetime.fromtimestamp(0, tz=UTC),
    )


def _parse_config(config: Mapping[str, object]) -> _IntercomConfig:
    """Validate and parse Intercom connector config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown intercom config keys: {', '.join(unknown)}")

    raw_app_id = config.get("app_id")
    app_id: str | None = None
    if raw_app_id is not None:
        if not isinstance(raw_app_id, str) or not _ID_RE.match(raw_app_id.strip()):
            raise ConnectorConfigError(
                "app_id must be a non-empty alphanumeric/hyphen/underscore identifier"
            )
        app_id = raw_app_id.strip()

    raw_teams = config.get("team_ids")
    team_ids: list[str] = []
    if raw_teams is not None:
        if not isinstance(raw_teams, list) or not raw_teams:
            raise ConnectorConfigError("team_ids must be a non-empty list of team IDs")
        seen: set[str] = set()
        for item in raw_teams:
            if not isinstance(item, str):
                raise ConnectorConfigError("each team_ids entry must be a string")
            tid = item.strip()
            if not _ID_RE.match(tid):
                raise ConnectorConfigError(f"invalid intercom team id {item!r}")
            if tid not in seen:
                seen.add(tid)
                team_ids.append(tid)

    bool_fields = (
        "include_conversations",
        "include_tickets",
        "include_articles",
        "include_notes",
        "include_closed",
    )
    flags: dict[str, bool] = {}
    for field_name in bool_fields:
        raw_val = config.get(field_name, True)
        if not isinstance(raw_val, bool):
            raise ConnectorConfigError(f"{field_name} must be a boolean")
        flags[field_name] = raw_val

    if not (
        flags["include_conversations"] or flags["include_tickets"] or flags["include_articles"]
    ):
        raise ConnectorConfigError(
            "at least one of include_conversations, include_tickets, or include_articles "
            "must be enabled"
        )

    raw_collection = config.get("collection_id")
    collection_id: str | None = None
    if raw_collection is not None:
        if not isinstance(raw_collection, str) or not raw_collection.strip():
            raise ConnectorConfigError("collection_id must be a non-empty string")
        collection_id = raw_collection.strip()

    return _IntercomConfig(
        app_id=app_id,
        team_ids=tuple(team_ids),
        include_conversations=flags["include_conversations"],
        include_tickets=flags["include_tickets"],
        include_articles=flags["include_articles"],
        include_notes=flags["include_notes"],
        include_closed=flags["include_closed"],
        collection_id=collection_id,
    )


def _conversation_deep_link(app_id: str, conversation_id: str) -> str:
    safe_app = quote(app_id, safe="")
    safe_id = quote(conversation_id, safe="")
    return f"https://app.intercom.com/a/inbox/{safe_app}/inbox/conversation/{safe_id}"


def _ticket_deep_link(app_id: str, ticket_id: str) -> str:
    safe_app = quote(app_id, safe="")
    safe_id = quote(ticket_id, safe="")
    return f"https://app.intercom.com/a/inbox/{safe_app}/inbox/ticket/{safe_id}"


def _article_deep_link(article: Mapping[str, Any], *, app_id: str, article_id: str) -> str:
    explicit = article.get("url")
    if isinstance(explicit, str) and explicit.startswith("https://"):
        return explicit
    safe_app = quote(app_id, safe="")
    safe_id = quote(article_id, safe="")
    return f"https://app.intercom.com/a/apps/{safe_app}/articles/articles/{safe_id}/show"


def _scope_ids_for_inbox_item(
    *,
    team_id: str | None,
    admin_assignee_id: str | None,
) -> frozenset[str]:
    if team_id is not None:
        return frozenset({f"team:{team_id}"})
    if admin_assignee_id is not None:
        return frozenset({f"admin:{admin_assignee_id}"})
    return frozenset({"workspace:inbox"})


def _author_label(author: object, admins_by_id: Mapping[str, Mapping[str, Any]]) -> str:
    if not isinstance(author, Mapping):
        return "Unknown"
    name = author.get("name")
    email = author.get("email")
    author_type = author.get("type")
    if isinstance(name, str) and name.strip():
        return name.strip()
    aid = _coerce_id(author.get("id"))
    if aid is not None and aid in admins_by_id:
        admin_name = admins_by_id[aid].get("name")
        if isinstance(admin_name, str) and admin_name.strip():
            return admin_name.strip()
    if isinstance(email, str) and email.strip():
        return email.strip()
    if isinstance(author_type, str) and author_type.strip():
        return author_type.strip()
    return "Unknown"


def _is_conversation_deleted(conv: Mapping[str, Any], *, include_closed: bool) -> bool:
    if conv.get("deleted") or conv.get("archived") or conv.get("removed"):
        return True
    state = conv.get("state")
    if isinstance(state, str):
        lower = state.lower()
        if lower in _DELETED_STATES:
            return True
        if not include_closed and lower == "closed":
            return True
    return False


def _is_ticket_deleted(ticket: Mapping[str, Any], *, include_closed: bool) -> bool:
    if ticket.get("deleted") or ticket.get("archived") or ticket.get("removed"):
        return True
    raw_state = ticket.get("ticket_state")
    state_str: str | None = None
    if isinstance(raw_state, str):
        state_str = raw_state.lower()
    elif isinstance(raw_state, Mapping):
        cat = raw_state.get("category") or raw_state.get("internal_label")
        if isinstance(cat, str):
            state_str = cat.lower()
    if state_str in _DELETED_STATES:
        return True
    if not include_closed:
        if ticket.get("open") is False or state_str in _CLOSED_TICKET_STATES:
            return True
    return False


def _is_article_live(article: Mapping[str, Any]) -> bool:
    if article.get("deleted") or article.get("archived"):
        return False
    state = article.get("state")
    return isinstance(state, str) and state.lower() == "published"


def _is_unprovable_conversation(conv: Mapping[str, Any]) -> bool:
    """True when a live conversation payload lacks every metadata/content field."""
    return (
        conv.get("source") is None
        and conv.get("title") is None
        and conv.get("state") is None
        and conv.get("conversation_parts") is None
    )


def _is_unprovable_ticket(ticket: Mapping[str, Any]) -> bool:
    """True when a live ticket payload lacks every metadata/content field."""
    return (
        ticket.get("ticket_attributes") is None
        and ticket.get("title") is None
        and ticket.get("ticket_state") is None
        and ticket.get("ticket_parts") is None
    )


def _snippet(text: str, *, limit: int = _TITLE_SNIPPET_MAX_CHARS) -> str:
    first_line = text.splitlines()[0].strip() if text else ""
    if len(first_line) <= limit:
        return first_line
    return first_line[: limit - 1].rstrip() + "…"


def _extract_tags(obj: Mapping[str, Any]) -> list[str]:
    raw = obj.get("tags")
    entries = raw.get("tags") if isinstance(raw, Mapping) else raw
    if not isinstance(entries, list):
        return []
    names: list[str] = []
    for entry in entries:
        if isinstance(entry, Mapping):
            name = entry.get("name")
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
        elif isinstance(entry, str) and entry.strip():
            names.append(entry.strip())
    return names


def _build_conversation_doc(
    conv: Mapping[str, Any],
    *,
    cfg: _IntercomConfig,
    directory: _WorkspaceDirectory,
    ctx: AclMappingContext,
) -> FetchedDoc | None:
    conv_id = _coerce_id(conv.get("id"))
    if conv_id is None:
        return None

    team_id = _coerce_id(conv.get("team_assignee_id"))
    admin_id = _coerce_id(conv.get("admin_assignee_id"))

    raw_acl = build_team_inbox_acl_payload(
        resource_type="conversation",
        team_id=team_id,
        admin_assignee_id=admin_id,
        teams_by_id=directory.teams_by_id,
        admins_by_id=directory.admins_by_id,
    )
    principals = _map_acl_impl(raw_acl, ctx)
    scope_ids = _scope_ids_for_inbox_item(team_id=team_id, admin_assignee_id=admin_id)

    source_obj = conv.get("source")
    source_map = source_obj if isinstance(source_obj, Mapping) else {}
    initial_body = extract_html_text(source_map.get("body"))
    subject = source_map.get("subject")
    raw_title = conv.get("title")

    title_candidate = (
        raw_title.strip()
        if isinstance(raw_title, str) and raw_title.strip()
        else extract_html_text(subject)
        if isinstance(subject, str) and subject.strip()
        else _snippet(initial_body)
    )
    title = title_candidate if title_candidate else f"Conversation #{conv_id}"

    lines: list[str] = [f"Intercom Conversation #{conv_id}: {title}"]
    state = conv.get("state")
    if isinstance(state, str) and state.strip():
        lines.append(f"State: {state.strip()}")
    if team_id is not None:
        team_obj = directory.teams_by_id.get(team_id)
        team_name = (
            str(team_obj.get("name"))
            if isinstance(team_obj, Mapping) and team_obj.get("name")
            else team_id
        )
        lines.append(f"Team Inbox: {team_name}")
    if admin_id is not None:
        admin_obj = directory.admins_by_id.get(admin_id)
        assignee_name = (
            str(admin_obj.get("name") or admin_obj.get("email"))
            if isinstance(admin_obj, Mapping)
            else admin_id
        )
        lines.append(f"Assignee: {assignee_name}")
    tags = _extract_tags(conv)
    if tags:
        lines.append(f"Tags: {', '.join(tags)}")

    if initial_body:
        author = _author_label(source_map.get("author"), directory.admins_by_id)
        lines.append("")
        lines.append(f"{author}: {initial_body}")

    raw_parts_container = conv.get("conversation_parts")
    raw_parts = (
        raw_parts_container.get("conversation_parts")
        if isinstance(raw_parts_container, Mapping)
        else raw_parts_container
    )
    if isinstance(raw_parts, list):
        for part in raw_parts:
            if not isinstance(part, Mapping):
                continue
            part_type = str(part.get("part_type") or "").lower()
            is_note = part_type == "note"
            if is_note and not cfg.include_notes:
                continue
            body_text = extract_html_text(part.get("body"))
            if not body_text:
                continue
            author = _author_label(part.get("author"), directory.admins_by_id)
            prefix = "[Internal Note] " if is_note else ""
            lines.append("")
            lines.append(f"{prefix}{author}: {body_text}")

    modified_at = _parse_epoch(conv.get("updated_at")) or _parse_epoch(conv.get("created_at"))
    return FetchedDoc(
        title=title,
        text="\n".join(lines).strip(),
        url=_conversation_deep_link(directory.app_id, conv_id),
        external_id=f"conversation:{conv_id}",
        modified_at=modified_at,
        acl=SourceAcl(principals=principals, scope_ids=scope_ids),
    )


def _build_ticket_doc(
    ticket: Mapping[str, Any],
    *,
    cfg: _IntercomConfig,
    directory: _WorkspaceDirectory,
    ctx: AclMappingContext,
) -> FetchedDoc | None:
    ticket_id = _coerce_id(ticket.get("id"))
    if ticket_id is None:
        return None

    team_id = _coerce_id(ticket.get("team_assignee_id"))
    admin_id = _coerce_id(ticket.get("admin_assignee_id"))

    raw_acl = build_team_inbox_acl_payload(
        resource_type="ticket",
        team_id=team_id,
        admin_assignee_id=admin_id,
        teams_by_id=directory.teams_by_id,
        admins_by_id=directory.admins_by_id,
    )
    principals = _map_acl_impl(raw_acl, ctx)
    scope_ids = _scope_ids_for_inbox_item(team_id=team_id, admin_assignee_id=admin_id)

    attrs = ticket.get("ticket_attributes")
    attrs_map = attrs if isinstance(attrs, Mapping) else {}
    raw_title = attrs_map.get("_default_title_") or ticket.get("title")
    title = (
        raw_title.strip()
        if isinstance(raw_title, str) and raw_title.strip()
        else f"Ticket #{ticket_id}"
    )

    lines: list[str] = [f"Intercom Ticket #{ticket_id}: {title}"]
    raw_state = ticket.get("ticket_state")
    if isinstance(raw_state, str) and raw_state.strip():
        lines.append(f"State: {raw_state.strip()}")
    elif isinstance(raw_state, Mapping):
        label = raw_state.get("internal_label") or raw_state.get("category")
        if isinstance(label, str) and label.strip():
            lines.append(f"State: {label.strip()}")
    category = ticket.get("category")
    if isinstance(category, str) and category.strip():
        lines.append(f"Category: {category.strip()}")
    if team_id is not None:
        team_obj = directory.teams_by_id.get(team_id)
        team_name = (
            str(team_obj.get("name"))
            if isinstance(team_obj, Mapping) and team_obj.get("name")
            else team_id
        )
        lines.append(f"Team Inbox: {team_name}")
    if admin_id is not None:
        admin_obj = directory.admins_by_id.get(admin_id)
        assignee_name = (
            str(admin_obj.get("name") or admin_obj.get("email"))
            if isinstance(admin_obj, Mapping)
            else admin_id
        )
        lines.append(f"Assignee: {assignee_name}")

    desc_text = extract_html_text(attrs_map.get("_default_description_"))
    if desc_text:
        lines.append("")
        lines.append(desc_text)

    for key, val in sorted(attrs_map.items()):
        if key.startswith("_default_") or val is None or val == "":
            continue
        lines.append(f"{key}: {val}")

    raw_parts_container = ticket.get("ticket_parts")
    raw_parts = (
        raw_parts_container.get("ticket_parts")
        if isinstance(raw_parts_container, Mapping)
        else raw_parts_container
    )
    if isinstance(raw_parts, list):
        for part in raw_parts:
            if not isinstance(part, Mapping):
                continue
            part_type = str(part.get("part_type") or "").lower()
            is_note = part_type == "note"
            if is_note and not cfg.include_notes:
                continue
            body_text = extract_html_text(part.get("body"))
            if not body_text:
                continue
            author = _author_label(part.get("author"), directory.admins_by_id)
            prefix = "[Internal Note] " if is_note else ""
            lines.append("")
            lines.append(f"{prefix}{author}: {body_text}")

    modified_at = _parse_epoch(ticket.get("updated_at")) or _parse_epoch(ticket.get("created_at"))
    return FetchedDoc(
        title=title,
        text="\n".join(lines).strip(),
        url=_ticket_deep_link(directory.app_id, ticket_id),
        external_id=f"ticket:{ticket_id}",
        modified_at=modified_at,
        acl=SourceAcl(principals=principals, scope_ids=scope_ids),
    )


def _build_article_doc(
    article: Mapping[str, Any],
    *,
    directory: _WorkspaceDirectory,
    ctx: AclMappingContext,
) -> FetchedDoc | None:
    article_id = _coerce_id(article.get("id"))
    if article_id is None:
        return None

    raw_acl = build_article_acl_payload(article, admins_by_id=directory.admins_by_id)
    principals = _map_acl_impl(raw_acl, ctx)

    parent_id = _coerce_id(article.get("parent_id"))
    scope_ids = (
        frozenset({f"collection:{parent_id}"})
        if parent_id is not None
        else frozenset({"help_center:public"})
    )

    raw_title = article.get("title")
    title = (
        raw_title.strip()
        if isinstance(raw_title, str) and raw_title.strip()
        else f"Article #{article_id}"
    )

    lines: list[str] = [title]
    description = article.get("description")
    if isinstance(description, str) and description.strip():
        lines.append("")
        lines.append(description.strip())
    body_text = extract_html_text(article.get("body"))
    if body_text:
        lines.append("")
        lines.append(body_text)

    modified_at = _parse_epoch(article.get("updated_at")) or _parse_epoch(article.get("created_at"))
    return FetchedDoc(
        title=title,
        text="\n".join(lines).strip(),
        url=_article_deep_link(article, app_id=directory.app_id, article_id=article_id),
        external_id=f"article:{article_id}",
        modified_at=modified_at,
        acl=SourceAcl(principals=principals, scope_ids=scope_ids),
    )


@dataclass(frozen=True, eq=False, repr=False)
class IntercomConnector:
    """Managed read-only Intercom connector (ADR-0019, Issue #1159)."""

    name = "intercom"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise Intercom source config (INV-8)."""
        parsed = _parse_config(config)
        out: dict[str, object] = {
            "include_conversations": parsed.include_conversations,
            "include_tickets": parsed.include_tickets,
            "include_articles": parsed.include_articles,
            "include_notes": parsed.include_notes,
            "include_closed": parsed.include_closed,
        }
        if parsed.app_id is not None:
            out["app_id"] = parsed.app_id
        if parsed.team_ids:
            out["team_ids"] = list(parsed.team_ids)
        if parsed.collection_id is not None:
            out["collection_id"] = parsed.collection_id
        return out

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Intercom OAuth 2.0 endpoints + pinned host set (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://app.intercom.com/oauth",
            token_url="https://api.intercom.io/auth/eagle/token",
            scopes=(
                "read_conversations",
                "read_tickets",
                "read_help_center",
                "read_admins",
                "read_teams",
            ),
            client_id=get_settings().intercom_oauth_client_id,
            client_secret=get_settings().intercom_oauth_client_secret,
            allowed_hosts=("app.intercom.com", "api.intercom.io"),
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange Intercom identity probe (``GET /me``)."""
        return await api.fetch_me_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed Intercom ACL mapper (articles vs team-inbox items)."""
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

    # --- workspace directory loader ------------------------------------------

    @classmethod
    async def _load_directory(
        cls,
        http: httpx.AsyncClient,
        *,
        cfg: _IntercomConfig,
        ctx: AclMappingContext,
    ) -> _WorkspaceDirectory:
        app_id = cfg.app_id
        if app_id is None:
            me = await api.fetch_me(http)
            app_obj = me.get("app")
            resolved = _coerce_id(app_obj.get("id_code")) if isinstance(app_obj, Mapping) else None
            app_id = resolved or "workspace"

        admins = await api.list_admins(http)
        admins_by_id: dict[str, Mapping[str, Any]] = {}
        for admin in admins:
            aid = _coerce_id(admin.get("id"))
            if aid is not None:
                admins_by_id[aid] = admin

        teams = await api.list_teams(http)
        teams_by_id: dict[str, Mapping[str, Any]] = {}
        team_hashes: dict[str, str] = {}
        for team in teams:
            tid = _coerce_id(team.get("id"))
            if tid is None:
                continue
            teams_by_id[tid] = team
            raw_acl = build_team_inbox_acl_payload(
                resource_type="conversation",
                team_id=tid,
                admin_assignee_id=None,
                teams_by_id=teams_by_id,
                admins_by_id=admins_by_id,
            )
            principals = cls.map_acl(raw_acl, ctx)
            team_hashes[tid] = _acl_hash(principals)

        return _WorkspaceDirectory(
            app_id=app_id,
            admins_by_id=admins_by_id,
            teams_by_id=teams_by_id,
            team_hashes=team_hashes,
        )

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of Intercom conversations, tickets, and articles.

        Captures the baseline ``updated_at`` cursor **before** enumeration
        begins so the first incremental replay covers the enumeration window
        (ADR-0019 §3).
        """
        cfg = _parse_config(source.config)
        ctx = _effective_acl_ctx(run.acl_context)

        # 1. Capture baseline timestamp BEFORE enumeration begins.
        baseline_ts = int(datetime.now(UTC).timestamp())
        directory = await cls._load_directory(run.http, cfg=cfg, ctx=ctx)

        docs: list[FetchedDoc] = []
        skipped = 0
        published_article_ids: set[str] = set()

        # 2. Conversations (with full parts & optional internal notes).
        if cfg.include_conversations:
            conversations = await api.list_conversations(run.http)
            for summary in conversations:
                conv_id = _coerce_id(summary.get("id"))
                if conv_id is None:
                    skipped += 1
                    continue
                if _is_conversation_deleted(summary, include_closed=cfg.include_closed):
                    skipped += 1
                    continue
                summary_team = _coerce_id(summary.get("team_assignee_id"))
                if not cfg.allows_team_id(summary_team):
                    continue
                detail = await api.get_conversation(run.http, conv_id)
                if detail is None:
                    skipped += 1
                    continue
                if _is_conversation_deleted(detail, include_closed=cfg.include_closed):
                    skipped += 1
                    continue
                detail_team = _coerce_id(detail.get("team_assignee_id"))
                if not cfg.allows_team_id(detail_team):
                    continue
                doc = _build_conversation_doc(detail, cfg=cfg, directory=directory, ctx=ctx)
                if doc is None:
                    skipped += 1
                    continue
                docs.append(doc)

        # 3. Tickets (with attributes & parts).
        if cfg.include_tickets:
            tickets = await api.search_all_tickets(
                run.http,
                query={"field": "created_at", "operator": ">", "value": 0},
            )
            for summary in tickets:
                ticket_id = _coerce_id(summary.get("id"))
                if ticket_id is None:
                    skipped += 1
                    continue
                if _is_ticket_deleted(summary, include_closed=cfg.include_closed):
                    skipped += 1
                    continue
                summary_team = _coerce_id(summary.get("team_assignee_id"))
                if not cfg.allows_team_id(summary_team):
                    continue
                detail = await api.get_ticket(run.http, ticket_id)
                if detail is None:
                    skipped += 1
                    continue
                if _is_ticket_deleted(detail, include_closed=cfg.include_closed):
                    skipped += 1
                    continue
                detail_team = _coerce_id(detail.get("team_assignee_id"))
                if not cfg.allows_team_id(detail_team):
                    continue
                doc = _build_ticket_doc(detail, cfg=cfg, directory=directory, ctx=ctx)
                if doc is None:
                    skipped += 1
                    continue
                docs.append(doc)

        # 4. Help Center articles (published only; drafts/archived skipped).
        if cfg.include_articles:
            articles = await api.list_articles(run.http)
            for article in articles:
                article_id = _coerce_id(article.get("id"))
                if article_id is None or not _is_article_live(article):
                    skipped += 1
                    continue
                doc = _build_article_doc(article, directory=directory, ctx=ctx)
                if doc is None:
                    skipped += 1
                    continue
                published_article_ids.add(article_id)
                docs.append(doc)

        baseline_cursor = _encode_cursor(
            updated_at=baseline_ts,
            team_hashes=directory.team_hashes,
            article_ids=sorted(published_article_ids),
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
        """Incremental ``updated_at`` search cursor replay (ADR-0019 §3).

        Yields atomic :class:`SyncPage` batches covering:

        * team-inbox ACL membership changes → ``stale_scope_ids``
          (``team:<id>``) + budget-bounded descendant re-examination
          (enumeration failure or budget exhaustion ⇒ ``PageIntegrity.INCOMPLETE``);
        * updated conversations & tickets via ``POST /conversations/search`` and
          ``POST /tickets/search`` with closed/deleted/out-of-scope
          reconciliation;
        * Help Center article updates, unpublish-to-draft transitions, and
          vanished-article deletion reconciliation;
        * invalid/corrupted or HTTP-410 cursor → :class:`CursorExpiredError`
          raised before any page is yielded.
        """
        cfg = _parse_config(source.config)
        ctx = _effective_acl_ctx(run.acl_context)
        parsed_cursor = _decode_cursor(cursor)

        # Load workspace directory; errors here surface as typed ConnectorError
        # before any page is yielded.
        directory = await cls._load_directory(run.http, cfg=cfg, ctx=ctx)
        logger = get_logger(__name__)

        high_water = parsed_cursor.updated_at
        known_articles: set[str] = set(parsed_cursor.article_ids)
        yielded_any = False
        refetch_budget = _CASCADE_REFETCH_BUDGET

        # 1. Team-inbox ACL cascade detection (compare cursor team_hashes vs live).
        changed_team_ids = sorted(
            {
                tid
                for tid in set(parsed_cursor.team_hashes) | set(directory.team_hashes)
                if parsed_cursor.team_hashes.get(tid) != directory.team_hashes.get(tid)
                and cfg.allows_team_id(tid)
            }
        )
        if changed_team_ids:
            cascade_upserts: list[FetchedDoc] = []
            cascade_deleted: set[str] = set()
            cascade_stale_scopes = frozenset(f"team:{tid}" for tid in changed_team_ids)
            cascade_incomplete = False
            seen_cascade_ids: set[str] = set()

            for tid in changed_team_ids:
                if cfg.include_conversations:
                    try:
                        team_convs = await api.search_all_conversations(
                            run.http,
                            query={"field": "team_assignee_id", "operator": "=", "value": tid},
                        )
                    except CursorExpiredError:
                        raise
                    except ConnectorError:
                        logger.warning("intercom_team_cascade_conv_enum_failed", team_id=tid)
                        cascade_incomplete = True
                        team_convs = []
                    for summary in team_convs:
                        conv_id = _coerce_id(summary.get("id"))
                        if conv_id is None:
                            cascade_incomplete = True
                            continue
                        ext_id = f"conversation:{conv_id}"
                        if ext_id in seen_cascade_ids:
                            continue
                        if refetch_budget <= 0:
                            cascade_incomplete = True
                            break
                        refetch_budget -= 1
                        seen_cascade_ids.add(ext_id)
                        if _is_conversation_deleted(summary, include_closed=cfg.include_closed):
                            cascade_deleted.add(ext_id)
                            continue
                        try:
                            detail = await api.get_conversation(run.http, conv_id)
                        except CursorExpiredError:
                            raise
                        except ConnectorError:
                            cascade_incomplete = True
                            continue
                        if detail is None or _is_conversation_deleted(
                            detail, include_closed=cfg.include_closed
                        ):
                            cascade_deleted.add(ext_id)
                            continue
                        doc = _build_conversation_doc(detail, cfg=cfg, directory=directory, ctx=ctx)
                        if doc is None:
                            cascade_incomplete = True
                            continue
                        cascade_upserts.append(doc)

                if cfg.include_tickets:
                    try:
                        team_tickets = await api.search_all_tickets(
                            run.http,
                            query={"field": "team_assignee_id", "operator": "=", "value": tid},
                        )
                    except CursorExpiredError:
                        raise
                    except ConnectorError:
                        logger.warning("intercom_team_cascade_ticket_enum_failed", team_id=tid)
                        cascade_incomplete = True
                        team_tickets = []
                    for summary in team_tickets:
                        ticket_id = _coerce_id(summary.get("id"))
                        if ticket_id is None:
                            cascade_incomplete = True
                            continue
                        ext_id = f"ticket:{ticket_id}"
                        if ext_id in seen_cascade_ids:
                            continue
                        if refetch_budget <= 0:
                            cascade_incomplete = True
                            break
                        refetch_budget -= 1
                        seen_cascade_ids.add(ext_id)
                        if _is_ticket_deleted(summary, include_closed=cfg.include_closed):
                            cascade_deleted.add(ext_id)
                            continue
                        try:
                            detail = await api.get_ticket(run.http, ticket_id)
                        except CursorExpiredError:
                            raise
                        except ConnectorError:
                            cascade_incomplete = True
                            continue
                        if detail is None or _is_ticket_deleted(
                            detail, include_closed=cfg.include_closed
                        ):
                            cascade_deleted.add(ext_id)
                            continue
                        doc = _build_ticket_doc(detail, cfg=cfg, directory=directory, ctx=ctx)
                        if doc is None:
                            cascade_incomplete = True
                            continue
                        cascade_upserts.append(doc)

            yielded_any = True
            yield SyncPage(
                upserts=tuple(cascade_upserts),
                deleted_external_ids=frozenset(cascade_deleted),
                next_cursor=_encode_cursor(
                    updated_at=high_water,
                    team_hashes=directory.team_hashes,
                    article_ids=sorted(known_articles),
                ),
                stale_scope_ids=cascade_stale_scopes,
                integrity=(
                    PageIntegrity.INCOMPLETE if cascade_incomplete else PageIntegrity.COMPLETE
                ),
            )

        # 2. Incremental conversations replay via POST /conversations/search.
        if cfg.include_conversations:
            starting_after: str | None = None
            for _ in range(api._MAX_PAGINATION_PAGES):
                payload = await api.search_conversations_page(
                    run.http,
                    query={
                        "field": "updated_at",
                        "operator": ">=",
                        "value": parsed_cursor.updated_at,
                    },
                    starting_after=starting_after,
                )
                raw_batch = payload.get("conversations")
                if not isinstance(raw_batch, list):
                    raise ConnectorError(
                        "intercom conversations search missing conversations list",
                        code="intercom_api_error",
                    )

                upserts: list[FetchedDoc] = []
                deleted: set[str] = set()
                incomplete = False

                for item in raw_batch:
                    if not isinstance(item, Mapping):
                        incomplete = True
                        continue
                    conv_id = _coerce_id(item.get("id"))
                    if conv_id is None:
                        incomplete = True
                        continue
                    item_updated = _epoch_int(item.get("updated_at"))
                    if item_updated is not None and item_updated > high_water:
                        high_water = item_updated
                    if _is_conversation_deleted(item, include_closed=cfg.include_closed):
                        deleted.add(f"conversation:{conv_id}")
                        continue
                    if _is_unprovable_conversation(item):
                        incomplete = True
                        continue
                    item_team = _coerce_id(item.get("team_assignee_id"))
                    if not cfg.allows_team_id(item_team):
                        deleted.add(f"conversation:{conv_id}")
                        continue
                    try:
                        detail = await api.get_conversation(run.http, conv_id)
                    except CursorExpiredError:
                        raise
                    except ConnectorError:
                        incomplete = True
                        continue
                    if detail is None or _is_conversation_deleted(
                        detail, include_closed=cfg.include_closed
                    ):
                        deleted.add(f"conversation:{conv_id}")
                        continue
                    detail_team = _coerce_id(detail.get("team_assignee_id"))
                    if not cfg.allows_team_id(detail_team):
                        deleted.add(f"conversation:{conv_id}")
                        continue
                    doc = _build_conversation_doc(detail, cfg=cfg, directory=directory, ctx=ctx)
                    if doc is None:
                        incomplete = True
                        continue
                    upserts.append(doc)

                nxt = api.extract_next_cursor(payload)
                if upserts or deleted or incomplete or nxt is not None:
                    yielded_any = True
                    yield SyncPage(
                        upserts=tuple(upserts),
                        deleted_external_ids=frozenset(deleted),
                        next_cursor=_encode_cursor(
                            updated_at=high_water,
                            team_hashes=directory.team_hashes,
                            article_ids=sorted(known_articles),
                        ),
                        integrity=(
                            PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE
                        ),
                    )
                if nxt is None or nxt == starting_after:
                    break
                starting_after = nxt
            else:
                raise ConnectorError(
                    "intercom conversations search pagination exceeded safety limit",
                    code="intercom_api_error",
                )

        # 3. Incremental tickets replay via POST /tickets/search.
        if cfg.include_tickets:
            starting_after = None
            for _ in range(api._MAX_PAGINATION_PAGES):
                payload = await api.search_tickets_page(
                    run.http,
                    query={
                        "field": "updated_at",
                        "operator": ">=",
                        "value": parsed_cursor.updated_at,
                    },
                    starting_after=starting_after,
                )
                raw_batch = payload.get("tickets")
                if not isinstance(raw_batch, list):
                    raise ConnectorError(
                        "intercom tickets search missing tickets list",
                        code="intercom_api_error",
                    )

                upserts = []
                deleted = set()
                incomplete = False

                for item in raw_batch:
                    if not isinstance(item, Mapping):
                        incomplete = True
                        continue
                    ticket_id = _coerce_id(item.get("id"))
                    if ticket_id is None:
                        incomplete = True
                        continue
                    item_updated = _epoch_int(item.get("updated_at"))
                    if item_updated is not None and item_updated > high_water:
                        high_water = item_updated
                    if _is_ticket_deleted(item, include_closed=cfg.include_closed):
                        deleted.add(f"ticket:{ticket_id}")
                        continue
                    if _is_unprovable_ticket(item):
                        incomplete = True
                        continue
                    item_team = _coerce_id(item.get("team_assignee_id"))
                    if not cfg.allows_team_id(item_team):
                        deleted.add(f"ticket:{ticket_id}")
                        continue
                    try:
                        detail = await api.get_ticket(run.http, ticket_id)
                    except CursorExpiredError:
                        raise
                    except ConnectorError:
                        incomplete = True
                        continue
                    if detail is None or _is_ticket_deleted(
                        detail, include_closed=cfg.include_closed
                    ):
                        deleted.add(f"ticket:{ticket_id}")
                        continue
                    detail_team = _coerce_id(detail.get("team_assignee_id"))
                    if not cfg.allows_team_id(detail_team):
                        deleted.add(f"ticket:{ticket_id}")
                        continue
                    doc = _build_ticket_doc(detail, cfg=cfg, directory=directory, ctx=ctx)
                    if doc is None:
                        incomplete = True
                        continue
                    upserts.append(doc)

                nxt = api.extract_next_cursor(payload)
                if upserts or deleted or incomplete or nxt is not None:
                    yielded_any = True
                    yield SyncPage(
                        upserts=tuple(upserts),
                        deleted_external_ids=frozenset(deleted),
                        next_cursor=_encode_cursor(
                            updated_at=high_water,
                            team_hashes=directory.team_hashes,
                            article_ids=sorted(known_articles),
                        ),
                        integrity=(
                            PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE
                        ),
                    )
                if nxt is None or nxt == starting_after:
                    break
                starting_after = nxt
            else:
                raise ConnectorError(
                    "intercom tickets search pagination exceeded safety limit",
                    code="intercom_api_error",
                )

        # 4. Help Center articles incremental update & deletion reconciliation.
        if cfg.include_articles:
            articles = await api.list_articles(run.http)
            article_upserts: list[FetchedDoc] = []
            article_deleted: set[str] = set()
            article_incomplete = False
            live_article_ids: set[str] = set()

            for article in articles:
                aid = _coerce_id(article.get("id"))
                if aid is None:
                    article_incomplete = True
                    continue
                item_updated = _epoch_int(article.get("updated_at"))
                if item_updated is not None and item_updated > high_water:
                    high_water = item_updated
                if not _is_article_live(article):
                    if aid in known_articles or (
                        item_updated is not None and item_updated >= parsed_cursor.updated_at
                    ):
                        article_deleted.add(f"article:{aid}")
                    continue
                live_article_ids.add(aid)
                is_new = aid not in known_articles
                is_modified = item_updated is not None and item_updated >= parsed_cursor.updated_at
                if is_new or is_modified:
                    doc = _build_article_doc(article, directory=directory, ctx=ctx)
                    if doc is None:
                        article_incomplete = True
                        continue
                    article_upserts.append(doc)

            # Previously known articles absent from /articles were deleted.
            for vanished_id in known_articles - live_article_ids:
                article_deleted.add(f"article:{vanished_id}")

            known_articles = live_article_ids
            if article_upserts or article_deleted or article_incomplete or not yielded_any:
                yielded_any = True
                yield SyncPage(
                    upserts=tuple(article_upserts),
                    deleted_external_ids=frozenset(article_deleted),
                    next_cursor=_encode_cursor(
                        updated_at=high_water,
                        team_hashes=directory.team_hashes,
                        article_ids=sorted(known_articles),
                    ),
                    integrity=(
                        PageIntegrity.INCOMPLETE if article_incomplete else PageIntegrity.COMPLETE
                    ),
                )

        # Always emit at least one terminal page so the framework learns the new baseline.
        if not yielded_any:
            yield SyncPage(
                upserts=(),
                deleted_external_ids=frozenset(),
                next_cursor=_encode_cursor(
                    updated_at=high_water,
                    team_hashes=directory.team_hashes,
                    article_ids=sorted(known_articles),
                ),
                integrity=PageIntegrity.COMPLETE,
            )


__all__ = (
    "IntercomConnector",
    "extract_html_text",
)
