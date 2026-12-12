"""Managed HubSpot connector — CRM objects, engagements, KB & team/owner ACL mirroring.

Issue #1154, ADR-0019 §2/§3/§4/§5. The single module boundary that talks to
HubSpot (ADR-0004): plain ``httpx`` against HubSpot CRM v3, Settings/Users/Teams
v3, and CMS Knowledge Base v3 REST APIs over the framework-supplied guarded,
authenticated ``run.http`` — no vendor SDK, no vault/DB access, no retained
module state.

Capabilities (auto-discovered off :class:`HubSpotConnector`):

* ``oauth_spec()`` — HubSpot OAuth 2.0 endpoints and pinned host set
  (``app.hubspot.com``, ``api.hubapi.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe
  (``GET /settings/v3/users/me``);
* ``sync(source, run)`` — full read-only enumeration of Companies, Deals,
  Tickets, Notes/Engagements, and Knowledge Base articles with HubSpot deep
  links and mirrored owner/team ACLs; captures baseline cursor before
  enumeration begins;
* ``fetch_changes(source, cursor, run)`` — incremental sync via HubSpot CRM v3
  ``hs_lastmodifieddate`` search + CMS KB ``updatedAfter`` replay + archived-
  object deletion reconciliation + active team/owner membership cascade
  invalidation (``stale_scope_ids`` + budget-bounded re-examination +
  fail-closed ``PageIntegrity.INCOMPLETE``);
* ``map_acl(raw, ctx)`` — pure, fail-closed owner + team membership + public KB
  principal mapper (:mod:`app.connectors.hubspot.acl`).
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
from app.connectors.hubspot import api
from app.connectors.hubspot.acl import map_acl as _map_acl_impl
from app.connectors.oauth import OAuthSpec
from app.domain.entities import Source

# Validation patterns preventing path traversal and injection.
_PORTAL_ID_RE = re.compile(r"^[0-9]{1,32}$")
_TEAM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Whitespace normalization for stripped HTML bodies.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Cursor schema version.
_CURSOR_VERSION = 1

# Bounded per-run cascade re-examination budget (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Default HubSpot object types indexed when config omits ``object_types``.
_DEFAULT_OBJECT_TYPES = (
    "companies",
    "deals",
    "tickets",
    "notes",
    "knowledge_base",
)

_CRM_OBJECT_TYPES = frozenset(
    {"companies", "deals", "tickets", "notes", "calls", "emails", "meetings", "tasks"}
)
_ENGAGEMENT_TYPES = frozenset({"notes", "calls", "emails", "meetings", "tasks"})
_ALL_OBJECT_TYPES = frozenset(
    {
        "companies",
        "deals",
        "tickets",
        "notes",
        "calls",
        "emails",
        "meetings",
        "tasks",
        "knowledge_base",
    }
)

# HubSpot canonical CRM object type IDs for deep links:
# https://app.hubspot.com/contacts/{portal_id}/record/{type_id}/{record_id}
_OBJECT_TYPE_IDS = MappingProxyType(
    {
        "companies": "0-2",
        "deals": "0-3",
        "tickets": "0-5",
        "notes": "0-46",
        "calls": "0-48",
        "emails": "0-49",
        "meetings": "0-47",
        "tasks": "0-27",
    }
)

_EXTERNAL_ID_PREFIXES = MappingProxyType(
    {
        "companies": "company",
        "deals": "deal",
        "tickets": "ticket",
        "notes": "note",
        "calls": "call",
        "emails": "email",
        "meetings": "meeting",
        "tasks": "task",
        "knowledge_base": "kb",
    }
)

# Properties requested per CRM object type.
_OBJECT_PROPERTIES = MappingProxyType(
    {
        "companies": (
            "name",
            "domain",
            "industry",
            "description",
            "about_us",
            "city",
            "state",
            "country",
            "annualrevenue",
            "numberofemployees",
            "lifecyclestage",
            "hubspot_owner_id",
            "hubspot_team_id",
            "hs_shared_team_ids",
            "hs_shared_user_ids",
            "hs_lastmodifieddate",
            "createdate",
        ),
        "deals": (
            "dealname",
            "dealstage",
            "pipeline",
            "amount",
            "closedate",
            "dealtype",
            "description",
            "hs_priority",
            "hubspot_owner_id",
            "hubspot_team_id",
            "hs_shared_team_ids",
            "hs_shared_user_ids",
            "hs_lastmodifieddate",
            "createdate",
        ),
        "tickets": (
            "subject",
            "content",
            "hs_pipeline",
            "hs_pipeline_stage",
            "hs_ticket_priority",
            "hs_ticket_category",
            "source_type",
            "hubspot_owner_id",
            "hubspot_team_id",
            "hs_shared_team_ids",
            "hs_shared_user_ids",
            "hs_lastmodifieddate",
            "createdate",
        ),
        "notes": (
            "hs_note_body",
            "hs_timestamp",
            "hubspot_owner_id",
            "hubspot_team_id",
            "hs_shared_team_ids",
            "hs_shared_user_ids",
            "hs_lastmodifieddate",
            "hs_createdate",
        ),
        "calls": (
            "hs_call_title",
            "hs_call_body",
            "hs_call_status",
            "hs_call_direction",
            "hs_call_duration",
            "hs_timestamp",
            "hubspot_owner_id",
            "hubspot_team_id",
            "hs_shared_team_ids",
            "hs_shared_user_ids",
            "hs_lastmodifieddate",
            "hs_createdate",
        ),
        "emails": (
            "hs_email_subject",
            "hs_email_text",
            "hs_email_html",
            "hs_email_direction",
            "hs_email_status",
            "hs_timestamp",
            "hubspot_owner_id",
            "hubspot_team_id",
            "hs_shared_team_ids",
            "hs_shared_user_ids",
            "hs_lastmodifieddate",
            "hs_createdate",
        ),
        "meetings": (
            "hs_meeting_title",
            "hs_meeting_body",
            "hs_meeting_outcome",
            "hs_meeting_start_time",
            "hs_meeting_end_time",
            "hs_timestamp",
            "hubspot_owner_id",
            "hubspot_team_id",
            "hs_shared_team_ids",
            "hs_shared_user_ids",
            "hs_lastmodifieddate",
            "hs_createdate",
        ),
        "tasks": (
            "hs_task_subject",
            "hs_task_body",
            "hs_task_status",
            "hs_task_priority",
            "hs_task_type",
            "hs_timestamp",
            "hubspot_owner_id",
            "hubspot_team_id",
            "hs_shared_team_ids",
            "hs_shared_user_ids",
            "hs_lastmodifieddate",
            "hs_createdate",
        ),
    }
)

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "portal_id",
        "object_types",
        "include_engagements",
        "include_knowledge_base",
        "kb_base_url",
        "team_ids",
        "owner_only",
        "collection_id",
    }
)

_DELETED_KB_STATES = frozenset({"ARCHIVED", "DELETED", "TRASHED"})
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_HEADING_LEVELS = MappingProxyType({"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6})
_BLOCK_TAGS = frozenset({"p", "div", "br", "section", "article", "blockquote", "pre"})


@dataclass(frozen=True, slots=True)
class _HubSpotConfig:
    portal_id: str
    object_types: tuple[str, ...]
    include_engagements: bool
    include_knowledge_base: bool
    kb_base_url: str | None
    team_ids: tuple[str, ...] | None
    owner_only: bool


@dataclass(frozen=True, slots=True)
class _ObjectCursor:
    modified_at: str
    known_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _HubSpotCursor:
    portal_id: str
    objects: Mapping[str, _ObjectCursor]
    team_fingerprints: Mapping[str, str]
    owner_fingerprints: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class _OwnerRecord:
    owner_id: str
    email: str | None
    archived: bool
    user_id: str | None
    team_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _UserRecord:
    user_id: str
    email: str | None
    archived: bool
    team_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _TeamRecord:
    team_id: str
    name: str
    member_emails: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _HubSpotDirectory:
    """Per-run immutable directory snapshot of HubSpot owners, users, and teams."""

    owners: Mapping[str, _OwnerRecord]
    users: Mapping[str, _UserRecord]
    teams: Mapping[str, _TeamRecord]
    team_fingerprints: Mapping[str, str]
    owner_fingerprints: Mapping[str, str]


class _HtmlTextExtractor(HTMLParser):
    """Call-local HTML-to-text extractor for HubSpot notes, emails, and KB articles."""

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


def extract_html_text(html: str) -> str:
    """Convert HubSpot HTML content (notes, emails, KB articles) to plain text."""
    if not html:
        return ""
    parser = _HtmlTextExtractor()
    parser.feed(html)
    parser.close()
    return _normalize_ws(parser.text())


def _validate_https_url(raw: object, *, label: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ConnectorConfigError(f"{label} must be a non-empty https URL", code="invalid_config")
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
            f"{label} must be a plain https:// URL without credentials or query",
            code="invalid_config",
        )
    return trimmed


def _parse_config(config: Mapping[str, object]) -> _HubSpotConfig:
    """Validate and parse HubSpot source config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(
            f"unknown hubspot config keys: {', '.join(unknown)}",
            code="invalid_config",
        )

    raw_portal = config.get("portal_id")
    if not isinstance(raw_portal, str):
        raise ConnectorConfigError(
            "hubspot config requires string portal_id", code="invalid_config"
        )
    portal_id = raw_portal.strip()
    if not _PORTAL_ID_RE.match(portal_id):
        raise ConnectorConfigError(
            "hubspot portal_id must be a non-empty numeric identifier",
            code="invalid_config",
        )

    include_engagements = config.get("include_engagements", True)
    if not isinstance(include_engagements, bool):
        raise ConnectorConfigError("include_engagements must be a boolean", code="invalid_config")

    include_knowledge_base = config.get("include_knowledge_base", True)
    if not isinstance(include_knowledge_base, bool):
        raise ConnectorConfigError(
            "include_knowledge_base must be a boolean", code="invalid_config"
        )

    owner_only = config.get("owner_only", False)
    if not isinstance(owner_only, bool):
        raise ConnectorConfigError("owner_only must be a boolean", code="invalid_config")

    raw_types = config.get("object_types")
    if raw_types is None:
        selected: list[str] = list(_DEFAULT_OBJECT_TYPES)
    else:
        if not isinstance(raw_types, list) or not raw_types:
            raise ConnectorConfigError(
                "object_types must be a non-empty list of HubSpot object types",
                code="invalid_config",
            )
        selected = []
        seen: set[str] = set()
        for item in raw_types:
            if not isinstance(item, str):
                raise ConnectorConfigError(
                    "each object_types entry must be a string", code="invalid_config"
                )
            key = item.strip().lower()
            if key not in _ALL_OBJECT_TYPES:
                raise ConnectorConfigError(
                    f"unsupported hubspot object type {item!r}", code="invalid_config"
                )
            if key not in seen:
                seen.add(key)
                selected.append(key)

    effective_types = [
        t
        for t in selected
        if (include_engagements or t not in _ENGAGEMENT_TYPES)
        and (include_knowledge_base or t != "knowledge_base")
    ]
    if not effective_types:
        raise ConnectorConfigError(
            "hubspot config selects no active object types",
            code="invalid_config",
        )

    raw_kb_url = config.get("kb_base_url")
    kb_base_url = (
        _validate_https_url(raw_kb_url, label="kb_base_url") if raw_kb_url is not None else None
    )

    team_ids: tuple[str, ...] | None = None
    raw_teams = config.get("team_ids")
    if raw_teams is not None:
        if not isinstance(raw_teams, list) or not raw_teams:
            raise ConnectorConfigError(
                "team_ids must be a non-empty list of team identifiers",
                code="invalid_config",
            )
        normalized_teams: list[str] = []
        seen_teams: set[str] = set()
        for item in raw_teams:
            if not isinstance(item, str):
                raise ConnectorConfigError(
                    "each team_ids entry must be a string", code="invalid_config"
                )
            tid = item.strip()
            if not _TEAM_ID_RE.match(tid):
                raise ConnectorConfigError(
                    f"invalid hubspot team_id {item!r}", code="invalid_config"
                )
            if tid not in seen_teams:
                seen_teams.add(tid)
                normalized_teams.append(tid)
        team_ids = tuple(normalized_teams)

    return _HubSpotConfig(
        portal_id=portal_id,
        object_types=tuple(effective_types),
        include_engagements=include_engagements,
        include_knowledge_base=include_knowledge_base,
        kb_base_url=kb_base_url,
        team_ids=team_ids,
        owner_only=owner_only,
    )


def _format_iso_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_timestamp(value: object) -> datetime | None:
    """Parse an ISO-8601 string or epoch-millisecond int/str into UTC datetime."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        seconds = value / 1000.0 if value > 10_000_000_000 else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.isdigit():
        num = int(text)
        seconds = num / 1000.0 if num > 10_000_000_000 else float(num)
        try:
            return datetime.fromtimestamp(seconds, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _iso_to_epoch_ms(iso_ts: str) -> str:
    parsed = _parse_timestamp(iso_ts)
    if parsed is None:
        raise CursorExpiredError("hubspot cursor carries an unparseable timestamp")
    return str(int(parsed.timestamp() * 1000))


def _fingerprint(payload: object) -> str:
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _team_fingerprint(member_emails: Sequence[str]) -> str:
    return _fingerprint(sorted({email.casefold() for email in member_emails if email}))


def _owner_fingerprint(email: str | None, archived: bool, team_ids: Sequence[str]) -> str:
    return _fingerprint(
        {
            "email": email.casefold() if email else None,
            "archived": archived,
            "teams": sorted(set(team_ids)),
        }
    )


def _encode_cursor(cursor: _HubSpotCursor) -> str:
    payload = {
        "v": _CURSOR_VERSION,
        "portal_id": cursor.portal_id,
        "objects": {
            obj_type: {
                "modified_at": entry.modified_at,
                "known_ids": list(entry.known_ids),
            }
            for obj_type, entry in sorted(cursor.objects.items())
        },
        "team_fingerprints": dict(sorted(cursor.team_fingerprints.items())),
        "owner_fingerprints": dict(sorted(cursor.owner_fingerprints.items())),
    }
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _decode_cursor(
    raw: str,
    *,
    expected_portal_id: str,
    expected_objects: tuple[str, ...],
) -> _HubSpotCursor:
    """Decode and validate a HubSpot sync cursor; raises CursorExpiredError on mismatch."""
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise CursorExpiredError("hubspot sync cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("hubspot sync cursor version mismatch")
    if parsed.get("portal_id") != expected_portal_id:
        raise CursorExpiredError("hubspot sync cursor portal_id mismatch")

    raw_objects = parsed.get("objects")
    if not isinstance(raw_objects, dict):
        raise CursorExpiredError("hubspot sync cursor missing objects map")

    objects: dict[str, _ObjectCursor] = {}
    for obj_type in expected_objects:
        raw_entry = raw_objects.get(obj_type)
        if not isinstance(raw_entry, dict):
            raise CursorExpiredError(f"hubspot sync cursor missing object state for {obj_type!r}")
        mod_at = raw_entry.get("modified_at")
        if not isinstance(mod_at, str) or _parse_timestamp(mod_at) is None:
            raise CursorExpiredError(f"hubspot sync cursor invalid modified_at for {obj_type!r}")
        raw_ids = raw_entry.get("known_ids", [])
        if not isinstance(raw_ids, list) or not all(isinstance(i, str) and i for i in raw_ids):
            raise CursorExpiredError(f"hubspot sync cursor malformed known_ids for {obj_type!r}")
        objects[obj_type] = _ObjectCursor(modified_at=mod_at, known_ids=tuple(sorted(set(raw_ids))))

    raw_team_fps = parsed.get("team_fingerprints", {})
    if not isinstance(raw_team_fps, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw_team_fps.items()
    ):
        raise CursorExpiredError("hubspot sync cursor malformed team_fingerprints")

    raw_owner_fps = parsed.get("owner_fingerprints", {})
    if not isinstance(raw_owner_fps, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw_owner_fps.items()
    ):
        raise CursorExpiredError("hubspot sync cursor malformed owner_fingerprints")

    return _HubSpotCursor(
        portal_id=expected_portal_id,
        objects=objects,
        team_fingerprints=dict(raw_team_fps),
        owner_fingerprints=dict(raw_owner_fps),
    )


def _split_semicolon_ids(value: object) -> tuple[str, ...]:
    """Parse HubSpot semicolon-delimited multi-ID properties (e.g. hs_shared_team_ids)."""
    if isinstance(value, list):
        return tuple(str(v).strip() for v in value if isinstance(v, str | int) and str(v).strip())
    if not isinstance(value, str) or not value.strip():
        return ()
    return tuple(part.strip() for part in value.split(";") if part.strip())


def _string_prop(props: Mapping[str, Any], key: str) -> str | None:
    value = props.get(key)
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    if isinstance(value, int | float):
        return str(value)
    return None


def _build_directory(
    raw_owners: Sequence[Mapping[str, Any]],
    raw_users: Sequence[Mapping[str, Any]],
    raw_teams: Sequence[Mapping[str, Any]],
) -> _HubSpotDirectory:
    """Assemble an immutable per-run directory of HubSpot owners, users, and teams."""
    users: dict[str, _UserRecord] = {}
    team_members_acc: dict[str, set[str]] = {}
    team_names: dict[str, str] = {}

    for u in raw_users:
        uid_val = u.get("id")
        if uid_val is None or isinstance(uid_val, bool):
            continue
        uid = str(uid_val).strip()
        if not uid:
            continue
        raw_email = u.get("email")
        email = raw_email.strip() if isinstance(raw_email, str) and raw_email.strip() else None
        archived = bool(u.get("archived")) or u.get("active") is False
        t_ids: list[str] = []
        primary = u.get("primaryTeamId")
        if (
            isinstance(primary, str | int)
            and not isinstance(primary, bool)
            and str(primary).strip()
        ):
            t_ids.append(str(primary).strip())
        secondary = u.get("secondaryTeamIds")
        if isinstance(secondary, list):
            for tid in secondary:
                if isinstance(tid, str | int) and not isinstance(tid, bool) and str(tid).strip():
                    t_ids.append(str(tid).strip())
        unique_tids = tuple(sorted(set(t_ids)))
        users[uid] = _UserRecord(user_id=uid, email=email, archived=archived, team_ids=unique_tids)
        if email and not archived:
            for tid in unique_tids:
                team_members_acc.setdefault(tid, set()).add(email.casefold())

    owners: dict[str, _OwnerRecord] = {}
    for o in raw_owners:
        oid_val = o.get("id")
        if oid_val is None or isinstance(oid_val, bool):
            continue
        oid = str(oid_val).strip()
        if not oid:
            continue
        raw_email = o.get("email")
        email = raw_email.strip() if isinstance(raw_email, str) and raw_email.strip() else None
        archived = bool(o.get("archived")) or o.get("active") is False
        user_id_raw = o.get("userId")
        user_id = (
            str(user_id_raw).strip()
            if isinstance(user_id_raw, str | int)
            and not isinstance(user_id_raw, bool)
            and str(user_id_raw).strip()
            else None
        )
        t_ids = []
        raw_owner_teams = o.get("teams")
        if isinstance(raw_owner_teams, list):
            for t in raw_owner_teams:
                if isinstance(t, Mapping):
                    tid_val = t.get("id")
                    if (
                        isinstance(tid_val, str | int)
                        and not isinstance(tid_val, bool)
                        and str(tid_val).strip()
                    ):
                        tid_str = str(tid_val).strip()
                        t_ids.append(tid_str)
                        t_name = t.get("name")
                        if isinstance(t_name, str) and t_name.strip():
                            team_names.setdefault(tid_str, t_name.strip())
        unique_tids = tuple(sorted(set(t_ids)))
        if email is None and user_id is not None and user_id in users:
            email = users[user_id].email
        owners[oid] = _OwnerRecord(
            owner_id=oid,
            email=email,
            archived=archived,
            user_id=user_id,
            team_ids=unique_tids,
        )
        if email and not archived:
            for tid in unique_tids:
                team_members_acc.setdefault(tid, set()).add(email.casefold())

    teams: dict[str, _TeamRecord] = {}
    for t in raw_teams:
        tid_val = t.get("id")
        if tid_val is None or isinstance(tid_val, bool):
            continue
        tid = str(tid_val).strip()
        if not tid:
            continue
        raw_name = t.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else tid
        team_names[tid] = name
        emails = set(team_members_acc.get(tid, set()))
        for key in ("userIds", "secondaryUserIds"):
            raw_uids = t.get(key)
            if isinstance(raw_uids, list):
                for raw_uid in raw_uids:
                    if isinstance(raw_uid, str | int) and not isinstance(raw_uid, bool):
                        uid = str(raw_uid).strip()
                        user_rec = users.get(uid)
                        if user_rec is not None and user_rec.email and not user_rec.archived:
                            emails.add(user_rec.email.casefold())
        # Also honor explicit member emails if returned by a team payload.
        raw_members = t.get("memberEmails")
        if isinstance(raw_members, list):
            for addr in raw_members:
                if isinstance(addr, str) and addr.strip():
                    emails.add(addr.strip().casefold())
        teams[tid] = _TeamRecord(team_id=tid, name=name, member_emails=tuple(sorted(emails)))

    # Note: only teams explicitly present in the HubSpot Teams API response are
    # registered in ``teams``; a team ID referenced on a CRM record that is NOT
    # in the Teams API response stays unmapped and fails closed per INV-2.
    team_fps = {tid: _team_fingerprint(rec.member_emails) for tid, rec in teams.items()}
    owner_fps = {
        oid: _owner_fingerprint(rec.email, rec.archived, rec.team_ids)
        for oid, rec in owners.items()
    }
    return _HubSpotDirectory(
        owners=owners,
        users=users,
        teams=teams,
        team_fingerprints=team_fps,
        owner_fingerprints=owner_fps,
    )


def _record_team_ids(props: Mapping[str, Any], directory: _HubSpotDirectory) -> tuple[str, ...]:
    """Collect all HubSpot team IDs attached to a CRM record."""
    team_ids: list[str] = []
    primary_team = _string_prop(props, "hubspot_team_id")
    if primary_team is not None:
        team_ids.append(primary_team)
    team_ids.extend(_split_semicolon_ids(props.get("hs_shared_team_ids")))
    return tuple(sorted(set(team_ids)))


def _record_matches_team_filter(
    props: Mapping[str, Any],
    *,
    allowed_teams: tuple[str, ...] | None,
    directory: _HubSpotDirectory,
) -> bool:
    if allowed_teams is None:
        return True
    allowed = set(allowed_teams)
    rec_teams = set(_record_team_ids(props, directory))
    if rec_teams & allowed:
        return True
    owner_id = _string_prop(props, "hubspot_owner_id")
    if owner_id is not None and owner_id in directory.owners:
        if set(directory.owners[owner_id].team_ids) & allowed:
            return True
    return False


def _build_crm_acl(
    record: Mapping[str, Any],
    *,
    object_type: str,
    cfg: _HubSpotConfig,
    directory: _HubSpotDirectory,
    ctx: AclMappingContext | None,
) -> SourceAcl:
    """Build mirrored ``SourceAcl`` for a CRM record (fail closed on unmapped owner/team)."""
    props = record.get("properties")
    props_map: Mapping[str, Any] = props if isinstance(props, Mapping) else {}
    archived = record.get("archived") is True

    grants: list[dict[str, object]] = []
    scope_ids: set[str] = {f"portal:{cfg.portal_id}", f"object:{object_type}"}

    owner_id = _string_prop(props_map, "hubspot_owner_id")
    if owner_id is not None:
        scope_ids.add(f"owner:{owner_id}")
        owner = directory.owners.get(owner_id)
        if owner is not None and owner.email is not None:
            grants.append(
                {
                    "type": "owner",
                    "role": "owner",
                    "email": owner.email,
                    "archived": owner.archived,
                    "inherited": False,
                }
            )
        else:
            # Unmapped owner fails closed (no email → maps to nothing).
            grants.append(
                {
                    "type": "owner",
                    "role": "owner",
                    "owner_id": owner_id,
                    "inherited": False,
                }
            )

    for shared_uid in _split_semicolon_ids(props_map.get("hs_shared_user_ids")):
        user = directory.users.get(shared_uid)
        if user is not None and user.email is not None:
            grants.append(
                {
                    "type": "user",
                    "role": "read",
                    "email": user.email,
                    "archived": user.archived,
                    "inherited": False,
                }
            )
        else:
            grants.append(
                {
                    "type": "user",
                    "role": "read",
                    "user_id": shared_uid,
                    "inherited": False,
                }
            )

    for tid in _record_team_ids(props_map, directory):
        scope_ids.add(f"team:{tid}")
        team = directory.teams.get(tid)
        if team is not None:
            grants.append(
                {
                    "type": "team",
                    "role": "team_member",
                    "team_id": tid,
                    "resolved": True,
                    "members": [{"email": email} for email in team.member_emails],
                    "inherited": True,
                }
            )
        else:
            # Unmapped team fails closed (INV-2).
            grants.append(
                {
                    "type": "team",
                    "role": "team_member",
                    "team_id": tid,
                    "resolved": False,
                    "inherited": True,
                }
            )

    raw_acl: dict[str, object] = {
        "archived": archived,
        "owner_only": cfg.owner_only,
        "grants": grants,
    }
    principals = _map_acl_impl(raw_acl, ctx) if ctx is not None else frozenset()
    return SourceAcl(principals=principals, scope_ids=frozenset(scope_ids))


def _build_kb_acl(
    article: Mapping[str, Any],
    *,
    cfg: _HubSpotConfig,
    directory: _HubSpotDirectory,
    ctx: AclMappingContext | None,
) -> SourceAcl:
    """Build mirrored ``SourceAcl`` for a HubSpot Knowledge Base article."""
    state = str(article.get("state") or "").upper()
    archived = article.get("archived") is True or state in _DELETED_KB_STATES
    access_raw = article.get("access") or article.get("visibility") or "PRIVATE"
    access = str(access_raw).upper()

    scope_ids: set[str] = {f"portal:{cfg.portal_id}", "object:knowledge_base"}
    grants: list[dict[str, object]] = []

    raw_team_ids = _split_semicolon_ids(article.get("allowedTeamIds"))
    raw_emails = article.get("allowedEmails")
    allowed_emails = (
        [e.strip() for e in raw_emails if isinstance(e, str) and e.strip()]
        if isinstance(raw_emails, list)
        else []
    )
    raw_groups = article.get("allowedGroups")
    allowed_groups = (
        [g.strip() for g in raw_groups if isinstance(g, str) and g.strip()]
        if isinstance(raw_groups, list)
        else []
    )
    raw_domains = article.get("allowedDomains")
    allowed_domains = (
        [d.strip() for d in raw_domains if isinstance(d, str) and d.strip()]
        if isinstance(raw_domains, list)
        else []
    )
    has_explicit_restrictions = bool(
        raw_team_ids or allowed_emails or allowed_groups or allowed_domains
    )

    if state == "PUBLISHED" and access == "PUBLIC" and not has_explicit_restrictions:
        grants.append({"type": "public", "role": "read", "inherited": False})
    else:
        owner_id = _string_prop(article, "hubspot_owner_id")
        if owner_id is not None:
            scope_ids.add(f"owner:{owner_id}")
            owner = directory.owners.get(owner_id)
            if owner is not None and owner.email is not None:
                grants.append(
                    {
                        "type": "owner",
                        "role": "owner",
                        "email": owner.email,
                        "archived": owner.archived,
                        "inherited": False,
                    }
                )
            else:
                grants.append(
                    {
                        "type": "owner",
                        "role": "owner",
                        "owner_id": owner_id,
                        "inherited": False,
                    }
                )

        author_email = _string_prop(article, "authorEmail")
        if author_email is not None:
            grants.append(
                {
                    "type": "owner",
                    "role": "owner",
                    "email": author_email,
                    "inherited": False,
                }
            )

        for email in allowed_emails:
            grants.append(
                {
                    "type": "user",
                    "role": "read",
                    "email": email,
                    "inherited": False,
                }
            )

        for tid in raw_team_ids:
            scope_ids.add(f"team:{tid}")
            team = directory.teams.get(tid)
            if team is not None:
                grants.append(
                    {
                        "type": "team",
                        "role": "team_member",
                        "team_id": tid,
                        "resolved": True,
                        "members": [{"email": email} for email in team.member_emails],
                        "inherited": True,
                    }
                )
            else:
                grants.append(
                    {
                        "type": "team",
                        "role": "team_member",
                        "team_id": tid,
                        "resolved": False,
                        "inherited": True,
                    }
                )

        for group_name in allowed_groups:
            grants.append({"type": "group", "role": "read", "name": group_name, "inherited": True})

        for domain_name in allowed_domains:
            grants.append(
                {"type": "domain", "role": "read", "domain": domain_name, "inherited": True}
            )

        if access == "GROUP" and not allowed_groups:
            grants.append({"type": "group", "role": "read", "name": "kb-group", "inherited": True})
        if access == "DOMAIN" and not allowed_domains:
            grants.append(
                {"type": "domain", "role": "read", "domain": "kb-domain", "inherited": True}
            )

    raw_acl: dict[str, object] = {
        "archived": archived,
        "owner_only": cfg.owner_only,
        "grants": grants,
    }
    principals = _map_acl_impl(raw_acl, ctx) if ctx is not None else frozenset()
    return SourceAcl(principals=principals, scope_ids=frozenset(scope_ids))


def _crm_deep_link(portal_id: str, object_type: str, record_id: str) -> str:
    type_id = _OBJECT_TYPE_IDS[object_type]
    safe_portal = quote(portal_id, safe="")
    safe_id = quote(record_id, safe="")
    return f"https://app.hubspot.com/contacts/{safe_portal}/record/{type_id}/{safe_id}"


def _kb_deep_link(article: Mapping[str, Any], *, cfg: _HubSpotConfig, article_id: str) -> str:
    raw_url = article.get("url")
    if isinstance(raw_url, str) and raw_url.strip().startswith("https://"):
        parsed = urlsplit(raw_url.strip())
        if parsed.hostname and "@" not in parsed.netloc:
            return raw_url.strip()
    slug = _string_prop(article, "slug")
    if cfg.kb_base_url is not None and slug is not None:
        return f"{cfg.kb_base_url}/{slug.lstrip('/')}"
    safe_portal = quote(cfg.portal_id, safe="")
    safe_id = quote(article_id, safe="")
    return f"https://app.hubspot.com/knowledge/{safe_portal}/articles/{safe_id}"


def _format_crm_doc(
    record: Mapping[str, Any],
    *,
    object_type: str,
    cfg: _HubSpotConfig,
    directory: _HubSpotDirectory,
    ctx: AclMappingContext | None,
) -> FetchedDoc | None:
    """Project one HubSpot CRM record into a domain ``FetchedDoc``."""
    raw_id = record.get("id")
    if not isinstance(raw_id, str | int) or isinstance(raw_id, bool):
        return None
    record_id = str(raw_id).strip()
    if not record_id:
        return None

    props = record.get("properties")
    if not isinstance(props, Mapping):
        return None

    prefix = _EXTERNAL_ID_PREFIXES[object_type]
    external_id = f"{prefix}:{record_id}"
    url = _crm_deep_link(cfg.portal_id, object_type, record_id)
    modified_at = _parse_timestamp(
        props.get("hs_lastmodifieddate") or record.get("updatedAt") or props.get("createdate")
    )

    lines: list[str] = []
    title = f"HubSpot {prefix.capitalize()} {record_id}"

    if object_type == "companies":
        name = _string_prop(props, "name") or title
        title = name
        lines.append(f"# Company: {name}")
        for label, key in (
            ("Domain", "domain"),
            ("Industry", "industry"),
            ("Lifecycle Stage", "lifecyclestage"),
            ("Annual Revenue", "annualrevenue"),
            ("Employees", "numberofemployees"),
            ("City", "city"),
            ("State", "state"),
            ("Country", "country"),
        ):
            val = _string_prop(props, key)
            if val:
                lines.append(f"{label}: {val}")
        for key in ("description", "about_us"):
            body = _string_prop(props, key)
            if body:
                lines.append("")
                lines.append(extract_html_text(body))

    elif object_type == "deals":
        name = _string_prop(props, "dealname") or title
        title = name
        lines.append(f"# Deal: {name}")
        for label, key in (
            ("Stage", "dealstage"),
            ("Pipeline", "pipeline"),
            ("Amount", "amount"),
            ("Close Date", "closedate"),
            ("Deal Type", "dealtype"),
            ("Priority", "hs_priority"),
        ):
            val = _string_prop(props, key)
            if val:
                lines.append(f"{label}: {val}")
        desc = _string_prop(props, "description")
        if desc:
            lines.append("")
            lines.append(extract_html_text(desc))

    elif object_type == "tickets":
        subj = _string_prop(props, "subject") or title
        title = subj
        lines.append(f"# Ticket: {subj}")
        for label, key in (
            ("Pipeline", "hs_pipeline"),
            ("Stage", "hs_pipeline_stage"),
            ("Priority", "hs_ticket_priority"),
            ("Category", "hs_ticket_category"),
            ("Source", "source_type"),
        ):
            val = _string_prop(props, key)
            if val:
                lines.append(f"{label}: {val}")
        content = _string_prop(props, "content")
        if content:
            lines.append("")
            lines.append(extract_html_text(content))

    elif object_type == "notes":
        body_raw = _string_prop(props, "hs_note_body") or ""
        body_text = extract_html_text(body_raw)
        first_line = body_text.splitlines()[0][:80] if body_text else ""
        title = f"Note: {first_line}" if first_line else f"HubSpot Note {record_id}"
        lines.append(f"# {title}")
        ts = _string_prop(props, "hs_timestamp")
        if ts:
            lines.append(f"Timestamp: {ts}")
        if body_text:
            lines.append("")
            lines.append(body_text)

    elif object_type == "calls":
        call_title = _string_prop(props, "hs_call_title") or f"HubSpot Call {record_id}"
        title = call_title
        lines.append(f"# Call: {call_title}")
        for label, key in (
            ("Status", "hs_call_status"),
            ("Direction", "hs_call_direction"),
            ("Duration", "hs_call_duration"),
            ("Timestamp", "hs_timestamp"),
        ):
            val = _string_prop(props, key)
            if val:
                lines.append(f"{label}: {val}")
        call_body = _string_prop(props, "hs_call_body")
        if call_body:
            lines.append("")
            lines.append(extract_html_text(call_body))

    elif object_type == "emails":
        subj = _string_prop(props, "hs_email_subject") or f"HubSpot Email {record_id}"
        title = subj
        lines.append(f"# Email: {subj}")
        for label, key in (
            ("Direction", "hs_email_direction"),
            ("Status", "hs_email_status"),
            ("Timestamp", "hs_timestamp"),
        ):
            val = _string_prop(props, key)
            if val:
                lines.append(f"{label}: {val}")
        email_text = _string_prop(props, "hs_email_text")
        email_html = _string_prop(props, "hs_email_html")
        if email_text:
            lines.append("")
            lines.append(_normalize_ws(email_text))
        elif email_html:
            lines.append("")
            lines.append(extract_html_text(email_html))

    elif object_type == "meetings":
        mtg_title = _string_prop(props, "hs_meeting_title") or f"HubSpot Meeting {record_id}"
        title = mtg_title
        lines.append(f"# Meeting: {mtg_title}")
        for label, key in (
            ("Outcome", "hs_meeting_outcome"),
            ("Start", "hs_meeting_start_time"),
            ("End", "hs_meeting_end_time"),
        ):
            val = _string_prop(props, key)
            if val:
                lines.append(f"{label}: {val}")
        meeting_body = _string_prop(props, "hs_meeting_body")
        if meeting_body:
            lines.append("")
            lines.append(extract_html_text(meeting_body))

    elif object_type == "tasks":
        task_title = _string_prop(props, "hs_task_subject") or f"HubSpot Task {record_id}"
        title = task_title
        lines.append(f"# Task: {task_title}")
        for label, key in (
            ("Status", "hs_task_status"),
            ("Priority", "hs_task_priority"),
            ("Type", "hs_task_type"),
            ("Timestamp", "hs_timestamp"),
        ):
            val = _string_prop(props, key)
            if val:
                lines.append(f"{label}: {val}")
        task_body = _string_prop(props, "hs_task_body")
        if task_body:
            lines.append("")
            lines.append(extract_html_text(task_body))

    owner_id = _string_prop(props, "hubspot_owner_id")
    if owner_id is not None:
        owner = directory.owners.get(owner_id)
        if owner is not None and owner.email:
            lines.append(f"Owner: {owner.email}")

    team_ids = _record_team_ids(props, directory)
    if team_ids:
        team_labels = [
            directory.teams[tid].name if tid in directory.teams else tid for tid in team_ids
        ]
        lines.append(f"Teams: {', '.join(team_labels)}")

    acl = _build_crm_acl(record, object_type=object_type, cfg=cfg, directory=directory, ctx=ctx)
    text = "\n".join(lines).strip()
    return FetchedDoc(
        title=title,
        text=text or title,
        url=url,
        external_id=external_id,
        modified_at=modified_at,
        acl=acl,
    )


def _format_kb_doc(
    article: Mapping[str, Any],
    *,
    cfg: _HubSpotConfig,
    directory: _HubSpotDirectory,
    ctx: AclMappingContext | None,
) -> FetchedDoc | None:
    """Project one HubSpot Knowledge Base article into a domain ``FetchedDoc``."""
    raw_id = article.get("id")
    if not isinstance(raw_id, str | int) or isinstance(raw_id, bool):
        return None
    article_id = str(raw_id).strip()
    if not article_id:
        return None

    title = _string_prop(article, "name") or _string_prop(article, "title")
    raw_body = _string_prop(article, "articleBody") or _string_prop(article, "body")
    if title is None and raw_body is None:
        return None

    resolved_title = title or f"HubSpot Knowledge Base Article {article_id}"
    lines: list[str] = [f"# {resolved_title}"]
    subtitle = _string_prop(article, "subtitle")
    if subtitle:
        lines.append(subtitle)
    for label, key in (
        ("Category", "category"),
        ("Subcategory", "subcategory"),
        ("State", "state"),
    ):
        val = _string_prop(article, key)
        if val:
            lines.append(f"{label}: {val}")
    if raw_body:
        extracted = extract_html_text(raw_body)
        if extracted:
            lines.append("")
            lines.append(extracted)

    modified_at = _parse_timestamp(article.get("updatedAt") or article.get("createdAt"))
    acl = _build_kb_acl(article, cfg=cfg, directory=directory, ctx=ctx)
    return FetchedDoc(
        title=resolved_title,
        text="\n".join(lines).strip(),
        url=_kb_deep_link(article, cfg=cfg, article_id=article_id),
        external_id=f"kb:{article_id}",
        modified_at=modified_at,
        acl=acl,
    )


@dataclass(frozen=True, eq=False, repr=False)
class HubSpotConnector:
    """Managed read-only HubSpot connector (Issue #1154, ADR-0019)."""

    name = "hubspot"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise HubSpot source config (INV-8)."""
        parsed = _parse_config(config)
        out: dict[str, object] = {
            "portal_id": parsed.portal_id,
            "object_types": list(parsed.object_types),
            "include_engagements": parsed.include_engagements,
            "include_knowledge_base": parsed.include_knowledge_base,
            "owner_only": parsed.owner_only,
        }
        if parsed.kb_base_url is not None:
            out["kb_base_url"] = parsed.kb_base_url
        if parsed.team_ids is not None:
            out["team_ids"] = list(parsed.team_ids)
        return out

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """HubSpot OAuth 2.0 endpoints + pinned host set (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://app.hubspot.com/oauth/authorize",
            token_url="https://api.hubapi.com/oauth/v1/token",
            scopes=(
                "crm.objects.companies.read",
                "crm.objects.deals.read",
                "tickets",
                "crm.objects.owners.read",
                "settings.users.read",
                "settings.users.teams.read",
                "cms.knowledge_base.articles.read",
            ),
            client_id=get_settings().hubspot_oauth_client_id,
            client_secret=get_settings().hubspot_oauth_client_secret,
            allowed_hosts=("app.hubspot.com", "api.hubapi.com"),
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange HubSpot identity probe (``GET /settings/v3/users/me``)."""
        return await api.fetch_me_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed owner + team membership + public KB ACL mapper."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe; reports faults as health result, never raises."""
        try:
            email = await api.fetch_me_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of HubSpot CRM objects, engagements, and KB."""
        cfg = _parse_config(source.config)
        ctx = run.acl_context

        # 1. Capture baseline timestamp BEFORE enumeration begins (ADR-0019 §3).
        baseline_ts = _format_iso_utc(datetime.now(UTC))

        # 2. Load owner, user, and team directory snapshot once for the run.
        directory = await cls._load_directory(run.http)

        docs: list[FetchedDoc] = []
        skipped = 0
        object_cursors: dict[str, _ObjectCursor] = {}

        for obj_type in cfg.object_types:
            known_ids: list[str] = []
            if obj_type == "knowledge_base":
                articles, _ = await api.list_kb_articles(run.http)
                for article in articles:
                    state = str(article.get("state") or "").upper()
                    if article.get("archived") is True or state in _DELETED_KB_STATES:
                        skipped += 1
                        continue
                    doc = _format_kb_doc(article, cfg=cfg, directory=directory, ctx=ctx)
                    if doc is None:
                        skipped += 1
                        continue
                    docs.append(doc)
                    raw_id = article.get("id")
                    if isinstance(raw_id, str | int) and not isinstance(raw_id, bool):
                        known_ids.append(str(raw_id).strip())
            else:
                props = _OBJECT_PROPERTIES[obj_type]
                records, _ = await api.list_crm_objects(
                    run.http, object_type=obj_type, properties=props, archived=False
                )
                for record in records:
                    if record.get("archived") is True:
                        skipped += 1
                        continue
                    rec_props = record.get("properties")
                    if not isinstance(rec_props, Mapping):
                        skipped += 1
                        continue
                    if not _record_matches_team_filter(
                        rec_props, allowed_teams=cfg.team_ids, directory=directory
                    ):
                        skipped += 1
                        continue
                    doc = _format_crm_doc(
                        record, object_type=obj_type, cfg=cfg, directory=directory, ctx=ctx
                    )
                    if doc is None:
                        skipped += 1
                        continue
                    docs.append(doc)
                    raw_id = record.get("id")
                    if isinstance(raw_id, str | int) and not isinstance(raw_id, bool):
                        known_ids.append(str(raw_id).strip())

            object_cursors[obj_type] = _ObjectCursor(
                modified_at=baseline_ts,
                known_ids=tuple(sorted(set(known_ids))),
            )

        baseline_cursor = _encode_cursor(
            _HubSpotCursor(
                portal_id=cfg.portal_id,
                objects=object_cursors,
                team_fingerprints=directory.team_fingerprints,
                owner_fingerprints=directory.owner_fingerprints,
            )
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
        """Incremental ``hs_lastmodifieddate`` + archived reconciliation + ACL cascade."""
        cfg = _parse_config(source.config)
        ctx = run.acl_context

        # Validate cursor BEFORE any I/O or yield (ADR-0019 §3).
        prev = _decode_cursor(
            cursor,
            expected_portal_id=cfg.portal_id,
            expected_objects=cfg.object_types,
        )

        # Load current directory and detect team / owner membership changes.
        directory = await cls._load_directory(run.http)
        changed_teams, changed_owners = _diff_directory_fingerprints(prev, directory)

        stale_scopes: set[str] = set()
        for tid in changed_teams:
            stale_scopes.add(f"team:{tid}")
        for oid in changed_owners:
            stale_scopes.add(f"owner:{oid}")

        next_objects: dict[str, _ObjectCursor] = dict(prev.objects)
        next_team_fps = dict(directory.team_fingerprints)
        next_owner_fps = dict(directory.owner_fingerprints)

        pending_upserts: list[FetchedDoc] = []
        emitted_ext_ids: set[str] = set()
        pending_deleted: set[str] = set()
        incomplete = False

        # 1. Active container-cascade invalidation when team or owner directory changes.
        if changed_teams or changed_owners:
            cascade_docs, cascade_ok = await cls._refetch_acl_cascade(
                run.http,
                cfg=cfg,
                directory=directory,
                ctx=ctx,
                changed_teams=changed_teams,
                changed_owners=changed_owners,
                budget=_CASCADE_REFETCH_BUDGET,
            )
            for doc in cascade_docs:
                if doc.external_id is not None:
                    emitted_ext_ids.add(doc.external_id)
                pending_upserts.append(doc)
            if not cascade_ok:
                # Fail closed immediately: stamp affected scopes + source-wide
                # INCOMPLETE without advancing fingerprints or object cursors.
                yield SyncPage(
                    upserts=tuple(pending_upserts),
                    deleted_external_ids=frozenset(),
                    next_cursor=_encode_cursor(prev),
                    stale_scope_ids=frozenset(stale_scopes),
                    integrity=PageIntegrity.INCOMPLETE,
                )
                return

        yielded_any = False

        # 2. Per-object incremental search + archived-object reconciliation.
        for obj_type in cfg.object_types:
            obj_state = prev.objects[obj_type]
            known_ids = set(obj_state.known_ids)
            high_water = obj_state.modified_at

            if obj_type == "knowledge_base":
                after: str | None = None
                seen_cursors: set[str] = set()
                for _ in range(api._MAX_PAGINATION_PAGES):
                    payload = await api.list_kb_articles_page(
                        run.http, updated_after=obj_state.modified_at, after=after
                    )
                    raw_results = payload.get("results")
                    results = raw_results if isinstance(raw_results, list) else []

                    page_upserts: list[FetchedDoc] = []
                    page_deleted: set[str] = set()
                    page_incomplete = False

                    for item in results:
                        if not isinstance(item, dict):
                            page_incomplete = True
                            continue
                        raw_id = item.get("id")
                        if not isinstance(raw_id, str | int) or isinstance(raw_id, bool):
                            page_incomplete = True
                            continue
                        aid = str(raw_id).strip()
                        if not aid:
                            page_incomplete = True
                            continue

                        mod_dt = _parse_timestamp(item.get("updatedAt") or item.get("createdAt"))
                        if mod_dt is not None:
                            mod_iso = _format_iso_utc(mod_dt)
                            if mod_iso > high_water:
                                high_water = mod_iso

                        state = str(item.get("state") or "").upper()
                        if item.get("archived") is True or state in _DELETED_KB_STATES:
                            page_deleted.add(f"kb:{aid}")
                            known_ids.discard(aid)
                            continue

                        kb_doc = _format_kb_doc(item, cfg=cfg, directory=directory, ctx=ctx)
                        if kb_doc is None:
                            page_incomplete = True
                            continue
                        known_ids.add(aid)
                        page_upserts.append(kb_doc)

                    next_after = api._next_after(payload)
                    has_more = next_after is not None and next_after not in seen_cursors
                    if has_more and next_after is not None:
                        seen_cursors.add(next_after)

                    next_objects[obj_type] = _ObjectCursor(
                        modified_at=high_water,
                        known_ids=tuple(sorted(known_ids)),
                    )

                    if page_upserts or page_deleted or page_incomplete or has_more:
                        combined_upserts = (*pending_upserts, *page_upserts)
                        combined_deleted = frozenset(pending_deleted | page_deleted)
                        combined_stale = frozenset(stale_scopes)
                        combined_incomplete = incomplete or page_incomplete
                        pending_upserts = []
                        pending_deleted = set()
                        stale_scopes = set()
                        incomplete = False

                        yield SyncPage(
                            upserts=combined_upserts,
                            deleted_external_ids=combined_deleted,
                            next_cursor=_encode_cursor(
                                _HubSpotCursor(
                                    portal_id=cfg.portal_id,
                                    objects=next_objects,
                                    team_fingerprints=next_team_fps,
                                    owner_fingerprints=next_owner_fps,
                                )
                            ),
                            stale_scope_ids=combined_stale,
                            integrity=(
                                PageIntegrity.INCOMPLETE
                                if combined_incomplete
                                else PageIntegrity.COMPLETE
                            ),
                        )
                        yielded_any = True

                    if not has_more:
                        break
                    after = next_after
                else:
                    raise ConnectorError(
                        "hubspot kb pagination exceeded safety limit",
                        code="hubspot_api_error",
                    )
                continue

            # CRM object incremental search via hs_lastmodifieddate >= cursor_ms.
            props = _OBJECT_PROPERTIES[obj_type]
            prefix = _EXTERNAL_ID_PREFIXES[obj_type]
            since_ms = _iso_to_epoch_ms(obj_state.modified_at)
            filter_groups: list[dict[str, Any]] = [
                {
                    "filters": [
                        {
                            "propertyName": "hs_lastmodifieddate",
                            "operator": "GTE",
                            "value": since_ms,
                        }
                    ]
                }
            ]

            after = None
            seen_cursors = set()
            for _ in range(api._MAX_PAGINATION_PAGES):
                payload = await api.search_crm_objects_page(
                    run.http,
                    object_type=obj_type,
                    properties=props,
                    filter_groups=filter_groups,
                    after=after,
                )
                raw_results = payload.get("results")
                results = raw_results if isinstance(raw_results, list) else []

                page_upserts = []
                page_deleted = set()
                page_incomplete = False

                for item in results:
                    if not isinstance(item, dict):
                        page_incomplete = True
                        continue
                    raw_id = item.get("id")
                    if not isinstance(raw_id, str | int) or isinstance(raw_id, bool):
                        page_incomplete = True
                        continue
                    rid = str(raw_id).strip()
                    if not rid:
                        page_incomplete = True
                        continue

                    item_props = item.get("properties")
                    if item.get("archived") is True:
                        page_deleted.add(f"{prefix}:{rid}")
                        known_ids.discard(rid)
                        continue

                    if not isinstance(item_props, Mapping):
                        page_incomplete = True
                        continue

                    mod_dt = _parse_timestamp(
                        item_props.get("hs_lastmodifieddate") or item.get("updatedAt")
                    )
                    if mod_dt is not None:
                        mod_iso = _format_iso_utc(mod_dt)
                        if mod_iso > high_water:
                            high_water = mod_iso

                    if not _record_matches_team_filter(
                        item_props, allowed_teams=cfg.team_ids, directory=directory
                    ):
                        if rid in known_ids:
                            page_deleted.add(f"{prefix}:{rid}")
                            known_ids.discard(rid)
                        continue

                    crm_doc = _format_crm_doc(
                        item, object_type=obj_type, cfg=cfg, directory=directory, ctx=ctx
                    )
                    if crm_doc is None:
                        page_incomplete = True
                        continue
                    known_ids.add(rid)
                    if crm_doc.external_id not in emitted_ext_ids:
                        page_upserts.append(crm_doc)
                        if crm_doc.external_id is not None:
                            emitted_ext_ids.add(crm_doc.external_id)

                next_after = api._next_after(payload)
                has_more = next_after is not None and next_after not in seen_cursors
                if has_more and next_after is not None:
                    seen_cursors.add(next_after)

                # On the terminal search page for this CRM object type, reconcile
                # archived/deleted objects via ``GET /crm/v3/objects/{type}?archived=true``.
                if not has_more:
                    archived_records, _ = await api.list_crm_objects(
                        run.http,
                        object_type=obj_type,
                        properties=(),
                        archived=True,
                    )
                    for archived_item in archived_records:
                        raw_arch_id = archived_item.get("id")
                        if isinstance(raw_arch_id, str | int) and not isinstance(raw_arch_id, bool):
                            arch_id = str(raw_arch_id).strip()
                            if arch_id:
                                page_deleted.add(f"{prefix}:{arch_id}")
                                known_ids.discard(arch_id)

                next_objects[obj_type] = _ObjectCursor(
                    modified_at=high_water,
                    known_ids=tuple(sorted(known_ids)),
                )

                if page_upserts or page_deleted or page_incomplete or has_more:
                    combined_upserts = (*pending_upserts, *page_upserts)
                    combined_deleted = frozenset(pending_deleted | page_deleted)
                    combined_stale = frozenset(stale_scopes)
                    combined_incomplete = incomplete or page_incomplete
                    pending_upserts = []
                    pending_deleted = set()
                    stale_scopes = set()
                    incomplete = False

                    yield SyncPage(
                        upserts=combined_upserts,
                        deleted_external_ids=combined_deleted,
                        next_cursor=_encode_cursor(
                            _HubSpotCursor(
                                portal_id=cfg.portal_id,
                                objects=next_objects,
                                team_fingerprints=next_team_fps,
                                owner_fingerprints=next_owner_fps,
                            )
                        ),
                        stale_scope_ids=combined_stale,
                        integrity=(
                            PageIntegrity.INCOMPLETE
                            if combined_incomplete
                            else PageIntegrity.COMPLETE
                        ),
                    )
                    yielded_any = True

                if not has_more:
                    break
                after = next_after
            else:
                raise ConnectorError(
                    "hubspot search pagination exceeded safety limit",
                    code="hubspot_api_error",
                )

        # Always emit at least one terminal page so the framework learns the
        # updated baseline cursor and any pending cascade signals (ADR-0019 §3).
        if not yielded_any or pending_upserts or pending_deleted or stale_scopes or incomplete:
            yield SyncPage(
                upserts=tuple(pending_upserts),
                deleted_external_ids=frozenset(pending_deleted),
                next_cursor=_encode_cursor(
                    _HubSpotCursor(
                        portal_id=cfg.portal_id,
                        objects=next_objects,
                        team_fingerprints=next_team_fps,
                        owner_fingerprints=next_owner_fps,
                    )
                ),
                stale_scope_ids=frozenset(stale_scopes),
                integrity=PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE,
            )

    # --- internal helpers ----------------------------------------------------

    @classmethod
    async def _load_directory(cls, http: httpx.AsyncClient) -> _HubSpotDirectory:
        raw_owners = await api.list_owners(http)
        raw_users = await api.list_users(http)
        raw_teams = await api.list_teams(http)
        return _build_directory(raw_owners, raw_users, raw_teams)

    @classmethod
    async def _refetch_acl_cascade(
        cls,
        http: httpx.AsyncClient,
        *,
        cfg: _HubSpotConfig,
        directory: _HubSpotDirectory,
        ctx: AclMappingContext | None,
        changed_teams: frozenset[str],
        changed_owners: frozenset[str],
        budget: int,
    ) -> tuple[list[FetchedDoc], bool]:
        """Re-examine objects affected by a team/owner directory change within budget."""
        refetched: list[FetchedDoc] = []
        seen_ext_ids: set[str] = set()
        remaining = budget

        for obj_type in cfg.object_types:
            if obj_type == "knowledge_base":
                try:
                    articles, truncated = await api.list_kb_articles(http, max_items=remaining)
                except ConnectorError:
                    return refetched, False
                if truncated:
                    return refetched, False
                for article in articles:
                    state = str(article.get("state") or "").upper()
                    if article.get("archived") is True or state in _DELETED_KB_STATES:
                        continue
                    article_teams = set(_split_semicolon_ids(article.get("allowedTeamIds")))
                    article_owner = _string_prop(article, "hubspot_owner_id")
                    affected = bool(article_teams & changed_teams) or (
                        article_owner is not None and article_owner in changed_owners
                    )
                    if not affected:
                        continue
                    if remaining <= 0:
                        return refetched, False
                    doc = _format_kb_doc(article, cfg=cfg, directory=directory, ctx=ctx)
                    if doc is not None and doc.external_id not in seen_ext_ids:
                        refetched.append(doc)
                        if doc.external_id is not None:
                            seen_ext_ids.add(doc.external_id)
                        remaining -= 1
                continue

            props = _OBJECT_PROPERTIES[obj_type]
            try:
                records, truncated = await api.list_crm_objects(
                    http,
                    object_type=obj_type,
                    properties=props,
                    archived=False,
                    max_items=remaining,
                )
            except ConnectorError:
                return refetched, False
            if truncated:
                return refetched, False

            for record in records:
                if record.get("archived") is True:
                    continue
                rec_props = record.get("properties")
                if not isinstance(rec_props, Mapping):
                    continue
                if not _record_matches_team_filter(
                    rec_props, allowed_teams=cfg.team_ids, directory=directory
                ):
                    continue
                rec_teams = set(_record_team_ids(rec_props, directory))
                rec_owner = _string_prop(rec_props, "hubspot_owner_id")
                affected = bool(rec_teams & changed_teams) or (
                    rec_owner is not None and rec_owner in changed_owners
                )
                if not affected:
                    continue
                if remaining <= 0:
                    return refetched, False
                doc = _format_crm_doc(
                    record, object_type=obj_type, cfg=cfg, directory=directory, ctx=ctx
                )
                if doc is not None and doc.external_id not in seen_ext_ids:
                    refetched.append(doc)
                    if doc.external_id is not None:
                        seen_ext_ids.add(doc.external_id)
                    remaining -= 1

        return refetched, True


def _diff_directory_fingerprints(
    prev: _HubSpotCursor, current: _HubSpotDirectory
) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(changed_team_ids, changed_owner_ids)`` between cursor and live directory."""
    changed_teams: set[str] = set()
    all_team_ids = set(prev.team_fingerprints) | set(current.team_fingerprints)
    for tid in all_team_ids:
        if prev.team_fingerprints.get(tid) != current.team_fingerprints.get(tid):
            changed_teams.add(tid)

    changed_owners: set[str] = set()
    all_owner_ids = set(prev.owner_fingerprints) | set(current.owner_fingerprints)
    for oid in all_owner_ids:
        if prev.owner_fingerprints.get(oid) != current.owner_fingerprints.get(oid):
            changed_owners.add(oid)

    return frozenset(changed_teams), frozenset(changed_owners)


__all__ = ("HubSpotConnector", "extract_html_text")
