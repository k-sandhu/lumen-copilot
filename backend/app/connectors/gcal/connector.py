"""The Google Calendar connector — read-only sync, attendee ACL mirroring & syncToken delta sync.

Issue #1148, ADR-0019 §2/§3/§5. The single module boundary that talks to
Google Calendar (ADR-0004): plain httpx against Calendar REST API v3 over the
framework's guarded, authenticated ``run.http`` — no Google SDK, no vault/DB/
config-secret access from connector code (ADR-0019 §4 prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Google OAuth 2.0 endpoints + ``calendar.readonly`` scope
  + pinned host set (``accounts.google.com``, ``oauth2.googleapis.com``,
  ``www.googleapis.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe
  (``GET /calendar/v3/calendars/primary``);
* ``sync(source, run)`` — full read-only enumeration of configured calendars
  (summaries, start/end times, attendees, organizer, descriptions, meeting
  links, attachment metadata), capturing per-calendar ``nextSyncToken`` +
  calendar ACL fingerprint as the baseline cursor;
* ``fetch_changes(source, cursor, run)`` — incremental ``syncToken`` replay
  yielding atomic :class:`SyncPage` batches, handling cancelled-event
  deletions, HTTP 410 → :class:`CursorExpiredError`, calendar ACL change
  cascades (``stale_scope_ids`` + budget-bounded event re-examination), and
  fail-closed ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed ACL mapping of calendar owner/ACL
  + explicit event organizer/attendees, restricting ``visibility="private"``
  / ``"confidential"`` events to owner and explicit participants only
  (:mod:`app.connectors.gcal.acl`).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncIterator, Mapping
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
from app.connectors.gcal import api
from app.connectors.gcal.acl import map_acl as _map_acl_impl
from app.connectors.oauth import OAuthSpec
from app.core.logging import get_logger
from app.domain.entities import Source

# Calendar id validation: admits "primary", user emails, and group calendar ids
# while rejecting path traversal, slashes, whitespace, and query injection.
_CALENDAR_ID_RE = re.compile(r"^[A-Za-z0-9_.@+-]{1,255}$")

# Whitespace normalization for event descriptions.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Tags whose inner content is dropped when stripping HTML from descriptions.
_SKIP_HTML_TAGS = frozenset({"script", "style", "noscript", "template"})
_BLOCK_HTML_TAGS = frozenset({"p", "div", "br", "li", "tr", "section", "blockquote"})

# Bounded calendar ACL fetch retries per calendar (ADR-0019 §2 fail closed).
_ACL_FETCH_ATTEMPTS = 2

# Cascade re-examination budget per incremental run (ADR-0019 §3): more
# affected events than this ⇒ integrity=incomplete (fail closed source-wide).
_CASCADE_REFETCH_BUDGET = 200

# Cursor schema version.
_CURSOR_VERSION = 1

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "calendar_ids",
        "include_description",
        "include_attendees",
        "collection_id",
    }
)


@dataclass(frozen=True, slots=True)
class _GcalConfig:
    """Validated Google Calendar source configuration."""

    calendar_ids: tuple[str, ...]
    include_description: bool
    include_attendees: bool


@dataclass(slots=True)
class _CalendarCursorState:
    """Per-calendar incremental cursor state encoded inside ``sources.sync_cursor``."""

    sync_token: str
    acl_hash: str
    page_token: str | None = None


class _DescriptionHtmlStripper(HTMLParser):
    """Strip HTML tags from Google Calendar descriptions into clean plain text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _SKIP_HTML_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if lower == "li":
            self._parts.append("\n- ")
        elif lower in _BLOCK_HTML_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _SKIP_HTML_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if lower in _BLOCK_HTML_TAGS:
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


def clean_description(raw: str) -> str:
    """Normalize a Google Calendar description (plain text or HTML) to readable text."""
    if not raw or not raw.strip():
        return ""
    if "<" in raw and ">" in raw:
        parser = _DescriptionHtmlStripper()
        parser.feed(raw)
        parser.close()
        return _normalize_ws(parser.text())
    return _normalize_ws(raw)


def _validate_calendar_id(raw: object) -> str:
    if not isinstance(raw, str):
        raise ConnectorConfigError("each calendar_ids entry must be a string")
    trimmed = raw.strip()
    if not trimmed or ".." in trimmed or not _CALENDAR_ID_RE.match(trimmed):
        raise ConnectorConfigError(f"invalid google calendar id {raw!r}")
    return trimmed


def _parse_config(config: Mapping[str, object]) -> _GcalConfig:
    """Validate and parse Google Calendar connector config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown gcal config keys: {', '.join(unknown)}")

    raw_calendars = config.get("calendar_ids")
    if not isinstance(raw_calendars, list) or not raw_calendars:
        raise ConnectorConfigError("calendar_ids must be a non-empty list of calendar ids")

    seen: set[str] = set()
    normalized: list[str] = []
    for item in raw_calendars:
        cid = _validate_calendar_id(item)
        if cid not in seen:
            seen.add(cid)
            normalized.append(cid)

    include_description = config.get("include_description", True)
    if not isinstance(include_description, bool):
        raise ConnectorConfigError("include_description must be a boolean")

    include_attendees = config.get("include_attendees", True)
    if not isinstance(include_attendees, bool):
        raise ConnectorConfigError("include_attendees must be a boolean")

    return _GcalConfig(
        calendar_ids=tuple(normalized),
        include_description=include_description,
        include_attendees=include_attendees,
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


def acl_fingerprint(calendar_acl: list[dict[str, Any]]) -> str:
    """Deterministic SHA-256 digest of a calendar's ACL rules (for cascade detection)."""
    canonical: list[dict[str, object]] = []
    for rule in calendar_acl:
        scope = rule.get("scope")
        scope_map = scope if isinstance(scope, Mapping) else {}
        raw_scope_value = scope_map.get("value")
        entry: dict[str, object] = {
            "role": rule.get("role"),
            "scope_type": scope_map.get("type"),
            "scope_value": (
                raw_scope_value.casefold() if isinstance(raw_scope_value, str) else raw_scope_value
            ),
            "deleted": bool(rule.get("deleted")),
            "has_expiration": "expirationTime" in rule or "expirationTime" in scope_map,
            "has_view": "view" in rule or "view" in scope_map,
        }
        canonical.append(entry)
    canonical.sort(key=lambda item: json.dumps(item, sort_keys=True))
    encoded = json.dumps(canonical, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _encode_cursor(states: Mapping[str, _CalendarCursorState]) -> str:
    calendars_payload: dict[str, dict[str, str]] = {}
    for cid in sorted(states):
        state = states[cid]
        entry: dict[str, str] = {
            "sync_token": state.sync_token,
            "acl_hash": state.acl_hash,
        }
        if state.page_token is not None:
            entry["page_token"] = state.page_token
        calendars_payload[cid] = entry
    return json.dumps(
        {"v": _CURSOR_VERSION, "calendars": calendars_payload},
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(
    cursor: str, *, expected_calendars: tuple[str, ...]
) -> dict[str, _CalendarCursorState]:
    """Decode and validate a stored cursor; invalid/mismatched ⇒ CursorExpiredError."""
    if not isinstance(cursor, str) or not cursor.strip():
        raise CursorExpiredError("gcal cursor is empty")
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("gcal cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("gcal cursor version is unsupported")
    raw_cals = parsed.get("calendars")
    if not isinstance(raw_cals, dict):
        raise CursorExpiredError("gcal cursor is missing calendars map")

    states: dict[str, _CalendarCursorState] = {}
    for cid in expected_calendars:
        entry = raw_cals.get(cid)
        if not isinstance(entry, dict):
            raise CursorExpiredError(f"gcal cursor is missing calendar {cid!r}")
        sync_token = entry.get("sync_token")
        acl_hash = entry.get("acl_hash")
        page_token = entry.get("page_token")
        if not isinstance(sync_token, str) or not sync_token.strip():
            raise CursorExpiredError(f"gcal cursor has invalid sync_token for {cid!r}")
        if not isinstance(acl_hash, str):
            raise CursorExpiredError(f"gcal cursor has invalid acl_hash for {cid!r}")
        if page_token is not None and (not isinstance(page_token, str) or not page_token.strip()):
            raise CursorExpiredError(f"gcal cursor has invalid page_token for {cid!r}")
        states[cid] = _CalendarCursorState(
            sync_token=sync_token,
            acl_hash=acl_hash,
            page_token=page_token,
        )
    return states


def _format_event_time(endpoint: object) -> str | None:
    if not isinstance(endpoint, Mapping):
        return None
    date_time = endpoint.get("dateTime")
    if isinstance(date_time, str) and date_time.strip():
        tz = endpoint.get("timeZone")
        if isinstance(tz, str) and tz.strip():
            return f"{date_time.strip()} ({tz.strip()})"
        return date_time.strip()
    all_day = endpoint.get("date")
    if isinstance(all_day, str) and all_day.strip():
        return f"{all_day.strip()} (all-day)"
    return None


def _format_person(person: Mapping[str, object]) -> str | None:
    display = person.get("displayName")
    email = person.get("email")
    name_str = display.strip() if isinstance(display, str) and display.strip() else None
    email_str = email.strip() if isinstance(email, str) and email.strip() else None
    if name_str and email_str:
        return f"{name_str} <{email_str}>"
    return email_str or name_str


def _extract_meeting_links(event: Mapping[str, Any]) -> tuple[str | None, list[str]]:
    """Extract conference solution name and deduplicated meeting links/dial-ins."""
    solution_name: str | None = None
    links: list[str] = []
    seen_uris: set[str] = set()

    hangout = event.get("hangoutLink")
    if isinstance(hangout, str) and hangout.strip():
        uri = hangout.strip()
        seen_uris.add(uri)
        links.append(f"- Video: {uri}")

    conf = event.get("conferenceData")
    if isinstance(conf, Mapping):
        solution = conf.get("conferenceSolution")
        if isinstance(solution, Mapping):
            raw_name = solution.get("name")
            if isinstance(raw_name, str) and raw_name.strip():
                solution_name = raw_name.strip()
        entry_points = conf.get("entryPoints")
        if isinstance(entry_points, list):
            for ep in entry_points:
                if not isinstance(ep, Mapping):
                    continue
                ep_uri = ep.get("uri")
                if not isinstance(ep_uri, str) or not ep_uri.strip():
                    continue
                uri_clean = ep_uri.strip()
                if uri_clean in seen_uris:
                    continue
                seen_uris.add(uri_clean)
                ep_type = ep.get("entryPointType")
                label = ep.get("label")
                pin = ep.get("pin")
                meeting_code = ep.get("meetingCode")
                prefix = (
                    str(ep_type).capitalize() if isinstance(ep_type, str) and ep_type else "Link"
                )
                parts = [f"- {prefix}: {uri_clean}"]
                if isinstance(label, str) and label.strip() and label.strip() != uri_clean:
                    parts.append(f"({label.strip()})")
                if isinstance(meeting_code, str) and meeting_code.strip():
                    parts.append(f"[code: {meeting_code.strip()}]")
                if isinstance(pin, str) and pin.strip():
                    parts.append(f"[pin: {pin.strip()}]")
                links.append(" ".join(parts))

    return solution_name, links


def _event_deep_link(event: Mapping[str, Any], *, event_id: str) -> str:
    html_link = event.get("htmlLink")
    if isinstance(html_link, str) and html_link.strip():
        trimmed = html_link.strip()
        parsed = urlsplit(trimmed)
        if parsed.scheme == "https" and parsed.hostname:
            return trimmed
    return f"https://calendar.google.com/calendar/event?eid={quote(event_id, safe='')}"


def _has_meaningful_event_metadata(event: Mapping[str, Any]) -> bool:
    """True when a live event carries enough fields to be interpreted safely."""
    return any(
        event.get(key) is not None
        for key in ("summary", "start", "end", "updated", "organizer", "attendees", "description")
    )


def _render_event_text(
    event: Mapping[str, Any],
    *,
    title: str,
    calendar_label: str,
    cfg: _GcalConfig,
) -> str:
    """Render a Google Calendar event into clean, citation-ready text."""
    sections: list[str] = [f"# {title}"]

    meta: list[str] = [f"Calendar: {calendar_label}"]
    start_str = _format_event_time(event.get("start"))
    end_str = _format_event_time(event.get("end"))
    if start_str and end_str:
        meta.append(f"When: {start_str} to {end_str}")
    elif start_str:
        meta.append(f"When: {start_str}")

    status = event.get("status")
    if isinstance(status, str) and status.strip():
        meta.append(f"Status: {status.strip()}")

    visibility = event.get("visibility")
    if isinstance(visibility, str) and visibility.strip() and visibility.strip() != "default":
        meta.append(f"Visibility: {visibility.strip()}")

    location = event.get("location")
    if isinstance(location, str) and location.strip():
        meta.append(f"Location: {location.strip()}")

    recurrence = event.get("recurrence")
    if isinstance(recurrence, list):
        rules = [r.strip() for r in recurrence if isinstance(r, str) and r.strip()]
        if rules:
            meta.append(f"Recurrence: {', '.join(rules)}")

    organizer = event.get("organizer")
    if isinstance(organizer, Mapping):
        org_str = _format_person(organizer)
        if org_str:
            meta.append(f"Organizer: {org_str}")

    sections.append("\n".join(meta))

    solution_name, meeting_links = _extract_meeting_links(event)
    if meeting_links:
        heading = f"## Meeting Links ({solution_name})" if solution_name else "## Meeting Links"
        sections.append(heading + "\n" + "\n".join(meeting_links))

    # Honour Google Calendar's guestsCanSeeOtherGuests=false privacy flag by
    # omitting the full guest roster from indexed prose when guests are hidden.
    raw_attendees = event.get("attendees")
    if (
        cfg.include_attendees
        and event.get("guestsCanSeeOtherGuests") is not False
        and isinstance(raw_attendees, list)
        and raw_attendees
    ):
        people_lines: list[str] = []
        room_lines: list[str] = []
        for att in raw_attendees:
            if not isinstance(att, Mapping):
                continue
            label = _format_person(att)
            if not label:
                continue
            if att.get("resource") is True:
                room_lines.append(f"- {label}")
                continue
            tags: list[str] = []
            resp = att.get("responseStatus")
            if isinstance(resp, str) and resp.strip():
                tags.append(resp.strip())
            if att.get("organizer") is True:
                tags.append("organizer")
            if att.get("optional") is True:
                tags.append("optional")
            suffix = f" ({', '.join(tags)})" if tags else ""
            people_lines.append(f"- {label}{suffix}")
        if people_lines:
            sections.append("## Attendees\n" + "\n".join(people_lines))
        if room_lines:
            sections.append("## Rooms / Resources\n" + "\n".join(room_lines))

    if cfg.include_description:
        raw_desc = event.get("description")
        if isinstance(raw_desc, str):
            desc_text = clean_description(raw_desc)
            if desc_text:
                sections.append(f"## Description\n{desc_text}")

    raw_attachments = event.get("attachments")
    if isinstance(raw_attachments, list) and raw_attachments:
        att_lines: list[str] = []
        for att in raw_attachments:
            if not isinstance(att, Mapping):
                continue
            att_title = att.get("title")
            att_url = att.get("fileUrl")
            att_mime = att.get("mimeType")
            title_part = (
                att_title.strip() if isinstance(att_title, str) and att_title.strip() else None
            )
            url_part = att_url.strip() if isinstance(att_url, str) and att_url.strip() else None
            if not title_part and not url_part:
                continue
            mime_part = (
                f" ({att_mime.strip()})" if isinstance(att_mime, str) and att_mime.strip() else ""
            )
            if title_part and url_part:
                att_lines.append(f"- {title_part}{mime_part}: {url_part}")
            else:
                att_lines.append(f"- {title_part or url_part}{mime_part}")
        if att_lines:
            sections.append("## Attachments\n" + "\n".join(att_lines))

    return "\n\n".join(sections)


@dataclass(frozen=True, eq=False, repr=False)
class GcalConnector:
    """Managed read-only Google Calendar connector (ADR-0019, Issue #1148)."""

    name = "gcal"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise Google Calendar source config (INV-8)."""
        parsed = _parse_config(config)
        return {
            "calendar_ids": list(parsed.calendar_ids),
            "include_description": parsed.include_description,
            "include_attendees": parsed.include_attendees,
        }

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Google OAuth 2.0 endpoints + ``calendar.readonly`` + pinned hosts."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
            token_url="https://oauth2.googleapis.com/token",
            scopes=("https://www.googleapis.com/auth/calendar.readonly",),
            client_id=get_settings().gcal_oauth_client_id,
            client_secret=get_settings().gcal_oauth_client_secret,
            allowed_hosts=(
                "accounts.google.com",
                "oauth2.googleapis.com",
                "www.googleapis.com",
            ),
            extra_authorize_params={"access_type": "offline", "prompt": "consent"},
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange Google account probe (``GET /calendars/primary``)."""
        return await api.fetch_primary_calendar_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed calendar ACL + event visibility/attendee mapper."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe (``GET /calendars/primary``); never raises."""
        try:
            email = await api.fetch_primary_calendar_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of configured calendars (ADR-0019 §3)."""
        cfg = _parse_config(source.config)
        ctx = run.acl_context

        docs: list[FetchedDoc] = []
        skipped = 0
        cursor_states: dict[str, _CalendarCursorState] = {}

        for calendar_id in cfg.calendar_ids:
            calendar = await api.get_calendar(run.http, calendar_id=calendar_id)
            cal_summary = calendar.get("summary")
            calendar_label = (
                cal_summary.strip()
                if isinstance(cal_summary, str) and cal_summary.strip()
                else calendar_id
            )
            calendar_acl = await api.list_calendar_acl(run.http, calendar_id=calendar_id)
            events, next_sync_token = await api.list_all_events(run.http, calendar_id=calendar_id)
            if next_sync_token is None:
                raise ConnectorError(
                    f"google calendar full sync returned no nextSyncToken for {calendar_id!r}",
                    code="gcal_api_error",
                )

            for event in events:
                if event.get("status") == "cancelled":
                    continue
                doc = cls._build_event_doc(
                    event,
                    calendar_id=calendar_id,
                    calendar_label=calendar_label,
                    calendar_acl=calendar_acl,
                    cfg=cfg,
                    ctx=ctx,
                )
                if doc is None:
                    skipped += 1
                    continue
                docs.append(doc)

            cursor_states[calendar_id] = _CalendarCursorState(
                sync_token=next_sync_token,
                acl_hash=acl_fingerprint(calendar_acl),
            )

        return FullSyncResult(
            docs=tuple(docs),
            baseline_cursor=_encode_cursor(cursor_states),
            skipped_count=skipped,
        )

    # --- incremental sync ----------------------------------------------------

    @classmethod
    async def fetch_changes(
        cls, source: Source, cursor: str, run: ConnectorRun
    ) -> AsyncIterator[SyncPage]:
        """Incremental ``syncToken`` replay per configured calendar (ADR-0019 §3).

        Yields one :class:`SyncPage` per Google Calendar response page so the
        framework commits document mutations, ``stale_scope_ids``, and
        ``next_cursor`` atomically. Handles:

        * ``status == "cancelled"`` events → ``deleted_external_ids``;
        * HTTP 410 or malformed cursor → :class:`CursorExpiredError` before any
          page is yielded;
        * calendar ACL fingerprint drift → ``stale_scope_ids`` with
          ``calendar:{calendar_id}`` + budget-bounded full event re-examination;
        * ACL fetch failure, cascade enumeration failure, budget exhaustion, or
          missing live-event metadata → ``PageIntegrity.INCOMPLETE``.
        """
        cfg = _parse_config(source.config)
        ctx = run.acl_context
        states = _decode_cursor(cursor, expected_calendars=cfg.calendar_ids)
        refetch_budget = _CASCADE_REFETCH_BUDGET

        for calendar_id in cfg.calendar_ids:
            state = states[calendar_id]
            active_sync_token = state.sync_token
            page_token = state.page_token
            calendar_acl: list[dict[str, Any]] | None = None
            acl_unavailable = False
            acl_changed = False
            current_acl_hash = state.acl_hash
            seen_upserts: set[str] = set()

            for page_index in range(api._MAX_PAGINATION_PAGES):
                payload = await api.list_events_page(
                    run.http,
                    calendar_id=calendar_id,
                    sync_token=active_sync_token,
                    page_token=page_token,
                )

                # Fetch current calendar ACL once per calendar AFTER the first
                # events.list call succeeds (so HTTP 410 / global 500 surfaces
                # directly before any ACL fallback logic runs).
                if page_index == 0:
                    calendar_acl = await cls._fetch_calendar_acl_bounded(
                        run.http, calendar_id=calendar_id
                    )
                    if calendar_acl is None:
                        acl_unavailable = True
                    else:
                        current_acl_hash = acl_fingerprint(calendar_acl)
                        acl_changed = current_acl_hash != state.acl_hash

                cal_summary = payload.get("summary")
                calendar_label = (
                    cal_summary.strip()
                    if isinstance(cal_summary, str) and cal_summary.strip()
                    else calendar_id
                )

                raw_items = payload.get("items")
                items = raw_items if isinstance(raw_items, list) else []

                upserts: list[FetchedDoc] = []
                deleted: set[str] = set()
                stale_scopes: set[str] = set()
                incomplete = acl_unavailable

                if acl_unavailable:
                    stale_scopes.add(f"calendar:{calendar_id}")

                for item in items:
                    if not isinstance(item, dict):
                        incomplete = True
                        continue
                    event_id = item.get("id")
                    if not isinstance(event_id, str) or not event_id.strip():
                        incomplete = True
                        continue
                    ext_id = f"event:{calendar_id}:{event_id}"

                    if item.get("status") == "cancelled":
                        deleted.add(ext_id)
                        continue

                    if not _has_meaningful_event_metadata(item):
                        incomplete = True
                        continue

                    if calendar_acl is None:
                        incomplete = True
                        continue

                    doc = cls._build_event_doc(
                        item,
                        calendar_id=calendar_id,
                        calendar_label=calendar_label,
                        calendar_acl=calendar_acl,
                        cfg=cfg,
                        ctx=ctx,
                    )
                    if doc is None:
                        incomplete = True
                        continue
                    seen_upserts.add(ext_id)
                    upserts.append(doc)

                next_page_token = payload.get("nextPageToken")
                has_more = isinstance(next_page_token, str) and bool(next_page_token)

                # On the terminal page of this calendar, if the calendar's ACL
                # changed since the last sync, emit stale_scope_ids and
                # re-examine all live events within budget (ADR-0019 §3).
                if not has_more and acl_changed and calendar_acl is not None:
                    stale_scopes.add(f"calendar:{calendar_id}")
                    refetched, used, complete = await cls._refetch_calendar_events(
                        run.http,
                        calendar_id=calendar_id,
                        calendar_label=calendar_label,
                        calendar_acl=calendar_acl,
                        cfg=cfg,
                        ctx=ctx,
                        already_emitted=seen_upserts,
                        budget=refetch_budget,
                    )
                    refetch_budget -= used
                    upserts.extend(refetched)
                    if not complete:
                        incomplete = True

                if has_more:
                    assert isinstance(next_page_token, str)  # noqa: S101
                    states[calendar_id] = _CalendarCursorState(
                        sync_token=active_sync_token,
                        acl_hash=state.acl_hash,
                        page_token=next_page_token,
                    )
                else:
                    raw_next_sync = payload.get("nextSyncToken")
                    next_sync = (
                        raw_next_sync
                        if isinstance(raw_next_sync, str) and raw_next_sync
                        else active_sync_token
                    )
                    states[calendar_id] = _CalendarCursorState(
                        sync_token=next_sync,
                        acl_hash=state.acl_hash if incomplete else current_acl_hash,
                        page_token=None,
                    )

                yield SyncPage(
                    upserts=tuple(upserts),
                    deleted_external_ids=frozenset(deleted),
                    next_cursor=_encode_cursor(states),
                    stale_scope_ids=frozenset(stale_scopes),
                    integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
                )

                if not has_more:
                    break
                assert isinstance(next_page_token, str)  # noqa: S101
                page_token = next_page_token
            else:
                raise ConnectorError(
                    "google calendar incremental pagination exceeded safety limit",
                    code="gcal_api_error",
                )

    # --- helpers -------------------------------------------------------------

    @classmethod
    async def _fetch_calendar_acl_bounded(
        cls, http: httpx.AsyncClient, *, calendar_id: str
    ) -> list[dict[str, Any]] | None:
        """Fetch calendar ACL with bounded retry; ``None`` = give up (fail closed)."""
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                return await api.list_calendar_acl(http, calendar_id=calendar_id)
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "gcal.acl_fetch_failed",
                        calendar_id=calendar_id,
                        code=exc.code,
                    )
                    return None
        return None  # pragma: no cover — loop always returns

    @classmethod
    async def _refetch_calendar_events(
        cls,
        http: httpx.AsyncClient,
        *,
        calendar_id: str,
        calendar_label: str,
        calendar_acl: list[dict[str, Any]],
        cfg: _GcalConfig,
        ctx: AclMappingContext | None,
        already_emitted: set[str],
        budget: int,
    ) -> tuple[list[FetchedDoc], int, bool]:
        """Re-examine all live events in ``calendar_id`` after a calendar ACL change.

        Returns ``(docs, used_budget, complete)``. Enumeration failure or
        exceeding ``budget`` returns ``complete=False`` so the page emits
        ``PageIntegrity.INCOMPLETE`` (ADR-0019 §3).
        """
        try:
            events, _ = await api.list_all_events(http, calendar_id=calendar_id)
        except ConnectorError as exc:
            get_logger(__name__).warning(
                "gcal.cascade_enumeration_failed",
                calendar_id=calendar_id,
                code=exc.code,
            )
            return [], 0, False

        docs: list[FetchedDoc] = []
        used = 0
        for event in events:
            if event.get("status") == "cancelled":
                continue
            event_id = event.get("id")
            if not isinstance(event_id, str) or not event_id.strip():
                continue
            ext_id = f"event:{calendar_id}:{event_id}"
            if ext_id in already_emitted:
                continue
            if used >= budget:
                return docs, used, False
            doc = cls._build_event_doc(
                event,
                calendar_id=calendar_id,
                calendar_label=calendar_label,
                calendar_acl=calendar_acl,
                cfg=cfg,
                ctx=ctx,
            )
            if doc is not None:
                docs.append(doc)
                already_emitted.add(ext_id)
                used += 1
        return docs, used, True

    @classmethod
    def _build_event_doc(
        cls,
        event: Mapping[str, Any],
        *,
        calendar_id: str,
        calendar_label: str,
        calendar_acl: list[dict[str, Any]],
        cfg: _GcalConfig,
        ctx: AclMappingContext | None,
    ) -> FetchedDoc | None:
        """Build one :class:`FetchedDoc` for a live Google Calendar event."""
        event_id = event.get("id")
        if not isinstance(event_id, str) or not event_id.strip():
            return None

        raw_summary = event.get("summary")
        title = (
            raw_summary.strip()
            if isinstance(raw_summary, str) and raw_summary.strip()
            else "(No title)"
        )

        effective_ctx = (
            ctx
            if ctx is not None
            else AclMappingContext(
                email_to_user_id=MappingProxyType({}),
                evaluated_at=datetime.fromtimestamp(0, tz=UTC),
            )
        )
        raw_acl: dict[str, object] = {
            "calendar_acl": calendar_acl,
            "visibility": event.get("visibility", "default"),
            "organizer": event.get("organizer"),
            "attendees": event.get("attendees", []),
        }
        principals = cls.map_acl(raw_acl, effective_ctx)

        text = _render_event_text(
            event,
            title=title,
            calendar_label=calendar_label,
            cfg=cfg,
        )
        modified_at = _parse_iso_utc(event.get("updated")) or _parse_iso_utc(event.get("created"))

        return FetchedDoc(
            title=title,
            text=text,
            url=_event_deep_link(event, event_id=event_id),
            external_id=f"event:{calendar_id}:{event_id}",
            modified_at=modified_at,
            acl=SourceAcl(
                principals=principals,
                scope_ids=frozenset({f"calendar:{calendar_id}"}),
            ),
            mime_type="text/plain",
        )


__all__ = ("GcalConnector", "acl_fingerprint", "clean_description")
