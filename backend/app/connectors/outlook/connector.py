"""The Outlook Mail & Calendar connector — delegated read-only Graph delta sync & ACL.

Issue #957, ADR-0019 §2/§3/§5. The single module boundary that talks to
Microsoft Graph Outlook Mail & Calendar (ADR-0004): plain ``httpx`` against
Microsoft Graph v1.0 over the framework's guarded, authenticated ``run.http`` —
no vendor SDK, no vault/DB/config-secret access from connector code (ADR-0019
§4 prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Microsoft Entra ID OAuth 2.0 read-only delegated scopes
  (``Mail.Read``, ``Calendars.Read``, ``User.Read``, ``offline_access``) +
  pinned host set (``login.microsoftonline.com``, ``graph.microsoft.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe
  (``GET /v1.0/me``);
* ``sync(source, run)`` — full read-only enumeration of delegated mail folders
  (``/me/mailFolders``, ``/me/messages/delta``) and calendar events
  (``/me/calendars``, ``/me/calendarView/delta``), capturing Graph delta links as
  the baseline cursor;
* ``fetch_changes(source, cursor, run)`` — incremental Graph delta replay
  yielding atomic :class:`SyncPage` batches, verifying mailbox owner identity
  binding (no cross-principal cursor reuse), handling tombstones (``@removed``
  and cancelled events), HTTP 410 / ``syncStateNotFound`` →
  :class:`CursorExpiredError`, scope invalidation via ``stale_scope_ids``, and
  fail-closed ``PageIntegrity.INCOMPLETE`` on budget exhaustion or mid-cascade
  errors;
* ``map_acl(raw, ctx)`` — pure, fail-closed delegated owner ACL mapper
  (:mod:`app.connectors.outlook.acl`). Every mail message and calendar event is
  strictly restricted to the authenticated delegated user's attested Lumen
  principal (INV-1 / INV-2).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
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
from app.connectors.outlook import api
from app.connectors.outlook.acl import build_delegated_owner_acl
from app.connectors.outlook.acl import map_acl as _map_acl_impl
from app.core.logging import get_logger
from app.domain.entities import Source

# Validation patterns preventing path traversal and query/header injection.
_GRAPH_ID_RE = re.compile(r"^[A-Za-z0-9_.,=+-]{1,256}$")
_TIMEZONE_RE = re.compile(r"^[A-Za-z0-9_/+ -]{1,128}$")

# Whitespace and control-char normalization for sanitized email/event bodies.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Allowed HTTPS hostnames for Outlook deep-link webLink citations.
_ALLOWED_WEBLINK_HOSTS = frozenset(
    {
        "outlook.office.com",
        "outlook.office365.com",
        "outlook.live.com",
    }
)

# HTML tags whose contents are never readable email/calendar prose.
_SKIP_HTML_TAGS = frozenset(
    {"script", "style", "head", "noscript", "template", "svg", "iframe", "object"}
)
_BLOCK_HTML_TAGS = frozenset(
    {"p", "div", "br", "li", "tr", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6"}
)

# Bounded pagination, window, and cascade re-examination limits.
_MAX_DELTA_PAGES = 200
_CASCADE_REFETCH_BUDGET = 200
_MAX_CONFIG_MESSAGES = 10_000
_MAX_CONFIG_EVENTS = 5_000
_MAX_WINDOW_DAYS = 365
_MAX_BODY_CHARS = 16_000
_CURSOR_VERSION = 1

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "include_mail",
        "include_calendar",
        "folder_ids",
        "exclude_folder_ids",
        "calendar_ids",
        "calendar_window_past_days",
        "calendar_window_future_days",
        "timezone",
        "max_messages",
        "max_events",
        "collection_id",
    }
)


@dataclass(frozen=True, slots=True)
class _OutlookConfig:
    """Validated Outlook Mail & Calendar connector configuration."""

    include_mail: bool
    include_calendar: bool
    folder_ids: tuple[str, ...]
    exclude_folder_ids: tuple[str, ...]
    calendar_ids: tuple[str, ...]
    calendar_window_past_days: int
    calendar_window_future_days: int
    timezone: str
    max_messages: int | None
    max_events: int | None


@dataclass(frozen=True, slots=True)
class _CursorState:
    """Decoded Outlook incremental delta cursor."""

    mailbox: str
    mail_deltas: dict[str, str]
    calendar_deltas: dict[str, str]


class _OutlookHtmlExtractor(HTMLParser):
    """Call-local HTML-to-text sanitizer for Outlook HTML bodies."""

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


def sanitize_outlook_text(
    raw: str, *, is_html: bool = False, max_chars: int = _MAX_BODY_CHARS
) -> str:
    """Strip unsafe HTML/control characters, normalize whitespace, and bound length."""
    if not raw:
        return ""
    if is_html:
        parser = _OutlookHtmlExtractor()
        parser.feed(raw)
        parser.close()
        text = parser.text()
    else:
        text = raw
    cleaned = _CONTROL_CHARS.sub("", text)
    collapsed = _WS_RUN.sub(" ", cleaned)
    collapsed = _BLANK_LINES.sub("\n\n", collapsed)
    normalized = "\n".join(line.strip() for line in collapsed.splitlines()).strip()
    if len(normalized) > max_chars:
        return normalized[:max_chars].rstrip() + "…"
    return normalized


def sanitize_outlook_weblink(raw_url: object, *, fallback: str) -> str:
    """Return a validated HTTPS Outlook deep link, or the canonical fallback URL."""
    if isinstance(raw_url, str) and raw_url.strip():
        candidate = raw_url.strip()
        parsed = urlsplit(candidate)
        if (
            parsed.scheme == "https"
            and (parsed.hostname or "").casefold() in _ALLOWED_WEBLINK_HOSTS
            and parsed.port is None
            and "@" not in parsed.netloc
        ):
            return candidate
    return fallback


def _parse_id_list(raw: object, *, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConnectorConfigError(
            f"{field_name} must be a list of Graph IDs",
            code="invalid_outlook_config",
        )
    seen: set[str] = set()
    normalized: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ConnectorConfigError(
                f"each {field_name} entry must be a string",
                code="invalid_outlook_config",
            )
        value = item.strip()
        if not _GRAPH_ID_RE.match(value):
            raise ConnectorConfigError(
                f"invalid Outlook ID {item!r} in {field_name}",
                code="invalid_outlook_config",
            )
        if value not in seen:
            seen.add(value)
            normalized.append(value)
    return tuple(normalized)


def _parse_positive_int(
    raw: object, *, field_name: str, minimum: int, maximum: int, default: int | None
) -> int | None:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ConnectorConfigError(
            f"{field_name} must be an integer",
            code="invalid_outlook_config",
        )
    if raw < minimum or raw > maximum:
        raise ConnectorConfigError(
            f"{field_name} must be between {minimum} and {maximum}",
            code="invalid_outlook_config",
        )
    return raw


def _parse_config(config: Mapping[str, object]) -> _OutlookConfig:
    """Validate and normalize Outlook connector config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(
            f"unknown outlook config keys: {', '.join(unknown)}",
            code="invalid_outlook_config",
        )

    include_mail = config.get("include_mail", True)
    if not isinstance(include_mail, bool):
        raise ConnectorConfigError(
            "include_mail must be a boolean",
            code="invalid_outlook_config",
        )

    include_calendar = config.get("include_calendar", True)
    if not isinstance(include_calendar, bool):
        raise ConnectorConfigError(
            "include_calendar must be a boolean",
            code="invalid_outlook_config",
        )

    if not include_mail and not include_calendar:
        raise ConnectorConfigError(
            "at least one of include_mail or include_calendar must be true",
            code="invalid_outlook_config",
        )

    folder_ids = _parse_id_list(config.get("folder_ids"), field_name="folder_ids")
    exclude_folder_ids = _parse_id_list(
        config.get("exclude_folder_ids"), field_name="exclude_folder_ids"
    )
    overlap = sorted(set(folder_ids) & set(exclude_folder_ids))
    if overlap:
        raise ConnectorConfigError(
            f"folder_ids and exclude_folder_ids cannot overlap: {', '.join(overlap)}",
            code="invalid_outlook_config",
        )

    calendar_ids = _parse_id_list(config.get("calendar_ids"), field_name="calendar_ids")

    past_days = _parse_positive_int(
        config.get("calendar_window_past_days"),
        field_name="calendar_window_past_days",
        minimum=1,
        maximum=_MAX_WINDOW_DAYS,
        default=30,
    )
    future_days = _parse_positive_int(
        config.get("calendar_window_future_days"),
        field_name="calendar_window_future_days",
        minimum=1,
        maximum=_MAX_WINDOW_DAYS,
        default=90,
    )
    assert past_days is not None and future_days is not None

    raw_tz = config.get("timezone", "UTC")
    if not isinstance(raw_tz, str) or not _TIMEZONE_RE.match(raw_tz.strip()):
        raise ConnectorConfigError(
            "timezone must be a valid non-empty time zone identifier",
            code="invalid_outlook_config",
        )
    timezone = raw_tz.strip()

    max_messages = _parse_positive_int(
        config.get("max_messages"),
        field_name="max_messages",
        minimum=1,
        maximum=_MAX_CONFIG_MESSAGES,
        default=None,
    )
    max_events = _parse_positive_int(
        config.get("max_events"),
        field_name="max_events",
        minimum=1,
        maximum=_MAX_CONFIG_EVENTS,
        default=None,
    )

    return _OutlookConfig(
        include_mail=include_mail,
        include_calendar=include_calendar,
        folder_ids=folder_ids,
        exclude_folder_ids=exclude_folder_ids,
        calendar_ids=calendar_ids,
        calendar_window_past_days=past_days,
        calendar_window_future_days=future_days,
        timezone=timezone,
        max_messages=max_messages,
        max_events=max_events,
    )


def _encode_cursor(
    *,
    mailbox: str,
    mail_deltas: Mapping[str, str],
    calendar_deltas: Mapping[str, str],
) -> str:
    payload: dict[str, object] = {
        "v": _CURSOR_VERSION,
        "mailbox": mailbox.casefold(),
        "mail_deltas": dict(sorted(mail_deltas.items())),
        "calendar_deltas": dict(sorted(calendar_deltas.items())),
    }
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _decode_delta_map(raw: object, *, label: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise CursorExpiredError(f"outlook cursor {label} is malformed")
    result: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise CursorExpiredError(f"outlook cursor {label} has invalid key")
        if not isinstance(value, str) or not value.strip():
            raise CursorExpiredError(f"outlook cursor {label} has invalid deltaLink")
        result[key] = api.validate_graph_url(value, as_cursor=True)
    return result


def _decode_cursor(cursor: str) -> _CursorState:
    """Decode and validate an Outlook delta cursor; raises CursorExpiredError if malformed."""
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("outlook cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("outlook cursor version mismatch")
    mailbox = parsed.get("mailbox")
    if not isinstance(mailbox, str) or not mailbox.strip():
        raise CursorExpiredError("outlook cursor missing mailbox identity binding")
    mail_deltas = _decode_delta_map(parsed.get("mail_deltas"), label="mail_deltas")
    calendar_deltas = _decode_delta_map(parsed.get("calendar_deltas"), label="calendar_deltas")
    if not mail_deltas and not calendar_deltas:
        raise CursorExpiredError("outlook cursor carries no delta links")
    return _CursorState(
        mailbox=mailbox.casefold().strip(),
        mail_deltas=mail_deltas,
        calendar_deltas=calendar_deltas,
    )


def _parse_iso_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _format_recipient(recipient: object) -> str | None:
    if not isinstance(recipient, Mapping):
        return None
    addr = recipient.get("emailAddress")
    if not isinstance(addr, Mapping):
        return None
    email = addr.get("address")
    name = addr.get("name")
    email_str = sanitize_outlook_text(email, max_chars=256) if isinstance(email, str) else ""
    name_str = sanitize_outlook_text(name, max_chars=256) if isinstance(name, str) else ""
    if name_str and email_str and name_str.casefold() != email_str.casefold():
        return f"{name_str} <{email_str}>"
    return email_str or name_str or None


def _format_recipient_list(raw: object, *, limit: int = 20) -> str:
    if not isinstance(raw, list):
        return ""
    formatted: list[str] = []
    for entry in raw[:limit]:
        item = _format_recipient(entry)
        if item:
            formatted.append(item)
    return ", ".join(formatted)


def _extract_body_text(item: Mapping[str, Any], *, max_chars: int = _MAX_BODY_CHARS) -> str:
    body = item.get("body")
    if isinstance(body, Mapping):
        content = body.get("content")
        content_type = str(body.get("contentType") or "text").casefold()
        if isinstance(content, str) and content.strip():
            return sanitize_outlook_text(
                content,
                is_html=(content_type == "html"),
                max_chars=max_chars,
            )
    preview = item.get("bodyPreview")
    if isinstance(preview, str) and preview.strip():
        return sanitize_outlook_text(preview, is_html=False, max_chars=max_chars)
    return ""


def _build_message_doc(
    msg: Mapping[str, Any],
    *,
    folder_id: str,
    folder_name: str,
    mailbox_email: str,
    principals: frozenset[str],
) -> FetchedDoc | None:
    msg_id = msg.get("id")
    if not isinstance(msg_id, str) or not msg_id.strip():
        return None
    subject_raw = msg.get("subject")
    subject = (
        sanitize_outlook_text(subject_raw, max_chars=300)
        if isinstance(subject_raw, str) and subject_raw.strip()
        else "(No Subject)"
    )
    sender = _format_recipient(msg.get("from"))
    to_line = _format_recipient_list(msg.get("toRecipients"))
    cc_line = _format_recipient_list(msg.get("ccRecipients"))
    received_raw = msg.get("receivedDateTime")
    received_str = received_raw.strip() if isinstance(received_raw, str) else ""
    modified_at = _parse_iso_datetime(msg.get("lastModifiedDateTime") or received_raw)
    body_text = _extract_body_text(msg)
    has_attachments = msg.get("hasAttachments") is True
    conv_id = msg.get("conversationId")
    conv_str = conv_id.strip() if isinstance(conv_id, str) and conv_id.strip() else msg_id

    lines = [f"Subject: {subject}", f"Folder: {folder_name}"]
    if sender:
        lines.append(f"From: {sender}")
    if to_line:
        lines.append(f"To: {to_line}")
    if cc_line:
        lines.append(f"Cc: {cc_line}")
    if received_str:
        lines.append(f"Date: {received_str}")
    if has_attachments:
        lines.append("Attachments: present (metadata available via live read)")
    if body_text:
        lines.append("")
        lines.append(body_text)

    fallback_url = f"https://outlook.office.com/mail/id/{quote(msg_id, safe='')}"
    url = sanitize_outlook_weblink(msg.get("webLink"), fallback=fallback_url)
    scope_ids = frozenset(
        {
            f"mailbox:{mailbox_email.casefold()}",
            f"folder:{folder_id}",
            f"conversation:{conv_str}",
        }
    )
    return FetchedDoc(
        title=subject,
        text="\n".join(lines),
        url=url,
        external_id=f"mail:{msg_id}",
        modified_at=modified_at,
        acl=SourceAcl(principals=principals, scope_ids=scope_ids),
        mime_type="text/plain",
    )


def _format_event_time(raw: object) -> str:
    if not isinstance(raw, Mapping):
        return ""
    dt = raw.get("dateTime")
    tz = raw.get("timeZone")
    dt_str = sanitize_outlook_text(dt, max_chars=64) if isinstance(dt, str) else ""
    tz_str = sanitize_outlook_text(tz, max_chars=64) if isinstance(tz, str) else ""
    if dt_str and tz_str:
        return f"{dt_str} ({tz_str})"
    return dt_str


def _build_event_doc(
    event: Mapping[str, Any],
    *,
    calendar_id: str,
    calendar_name: str,
    mailbox_email: str,
    principals: frozenset[str],
) -> FetchedDoc | None:
    event_id = event.get("id")
    if not isinstance(event_id, str) or not event_id.strip():
        return None
    subject_raw = event.get("subject")
    subject = (
        sanitize_outlook_text(subject_raw, max_chars=300)
        if isinstance(subject_raw, str) and subject_raw.strip()
        else "(No Title)"
    )
    start_str = _format_event_time(event.get("start"))
    end_str = _format_event_time(event.get("end"))
    organizer = _format_recipient(event.get("organizer"))
    attendees_line = _format_recipient_list(event.get("attendees"))
    loc_obj = event.get("location")
    loc_name = loc_obj.get("displayName") if isinstance(loc_obj, Mapping) else None
    location = sanitize_outlook_text(loc_name, max_chars=300) if isinstance(loc_name, str) else ""
    raw_sensitivity = event.get("sensitivity")
    sensitivity = (
        sanitize_outlook_text(raw_sensitivity, max_chars=64)
        if isinstance(raw_sensitivity, str)
        else "normal"
    )
    body_text = _extract_body_text(event)
    modified_at = _parse_iso_datetime(event.get("lastModifiedDateTime"))

    lines = [f"Event: {subject}", f"Calendar: {calendar_name}"]
    if start_str:
        lines.append(f"Start: {start_str}")
    if end_str:
        lines.append(f"End: {end_str}")
    if location:
        lines.append(f"Location: {location}")
    if organizer:
        lines.append(f"Organizer: {organizer}")
    if attendees_line:
        lines.append(f"Attendees: {attendees_line}")
    if sensitivity:
        lines.append(f"Sensitivity: {sensitivity}")
    if body_text:
        lines.append("")
        lines.append(body_text)

    fallback_url = f"https://outlook.office.com/calendar/item/{quote(event_id, safe='')}"
    url = sanitize_outlook_weblink(event.get("webLink"), fallback=fallback_url)
    scope_ids = frozenset(
        {
            f"mailbox:{mailbox_email.casefold()}",
            f"calendar:{calendar_id}",
        }
    )
    return FetchedDoc(
        title=subject,
        text="\n".join(lines),
        url=url,
        external_id=f"event:{calendar_id}:{event_id}",
        modified_at=modified_at,
        acl=SourceAcl(principals=principals, scope_ids=scope_ids),
        mime_type="text/plain",
    )


class OutlookConnector:
    """Read-only delegated Microsoft Graph Outlook Mail & Calendar connector."""

    name: str = "outlook"

    # --- OAuth capability ----------------------------------------------------

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Microsoft Entra ID OAuth 2.0 read-only delegated endpoints + pinned hosts."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
            token_url="https://login.microsoftonline.com/common/oauth2/v2.0/token",
            scopes=(
                "Mail.Read",
                "Calendars.Read",
                "User.Read",
                "offline_access",
            ),
            client_id=get_settings().outlook_oauth_client_id,
            client_secret=get_settings().outlook_oauth_client_secret,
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

    # --- ACL capability ------------------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed delegated Outlook ACL mapper."""
        return _map_acl_impl(raw, ctx)

    # --- Base protocol -------------------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate and normalize Outlook connector config (portable JSON)."""
        cfg = _parse_config(config)
        normalized: dict[str, object] = {
            "include_mail": cfg.include_mail,
            "include_calendar": cfg.include_calendar,
            "folder_ids": list(cfg.folder_ids),
            "exclude_folder_ids": list(cfg.exclude_folder_ids),
            "calendar_ids": list(cfg.calendar_ids),
            "calendar_window_past_days": cfg.calendar_window_past_days,
            "calendar_window_future_days": cfg.calendar_window_future_days,
            "timezone": cfg.timezone,
        }
        if cfg.max_messages is not None:
            normalized["max_messages"] = cfg.max_messages
        if cfg.max_events is not None:
            normalized["max_events"] = cfg.max_events
        if "collection_id" in config and config["collection_id"] is not None:
            normalized["collection_id"] = str(config["collection_id"])
        return normalized

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap reachability + identity probe against ``GET /v1.0/me``."""
        del source
        try:
            email = await api.fetch_me_email(run.http)
        except ConnectorError as exc:
            return ConnectorHealth(healthy=False, detail=exc.detail)
        if not email:
            return ConnectorHealth(
                healthy=False, detail="outlook account profile missing email identity"
            )
        return ConnectorHealth(healthy=True, detail=f"connected as {email}")

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of delegated Outlook mail folders & calendars."""
        cfg = _parse_config(source.config)
        mailbox_email = await api.fetch_me_email(run.http)
        if not mailbox_email:
            raise ConnectorError(
                "outlook account profile missing email identity",
                code="outlook_identity_missing",
            )

        principals = (
            cls.map_acl(build_delegated_owner_acl(mailbox_email), run.acl_context)
            if run.acl_context is not None
            else frozenset()
        )
        docs: list[FetchedDoc] = []
        skipped = 0
        mail_deltas: dict[str, str] = {}
        calendar_deltas: dict[str, str] = {}

        if cfg.include_mail:
            mail_docs, mail_skipped, mail_deltas = await cls._sync_mail(
                run.http,
                cfg=cfg,
                mailbox_email=mailbox_email,
                principals=principals,
            )
            docs.extend(mail_docs)
            skipped += mail_skipped

        if cfg.include_calendar:
            cal_docs, cal_skipped, calendar_deltas = await cls._sync_calendar(
                run.http,
                cfg=cfg,
                mailbox_email=mailbox_email,
                principals=principals,
            )
            docs.extend(cal_docs)
            skipped += cal_skipped

        baseline_cursor = (
            _encode_cursor(
                mailbox=mailbox_email,
                mail_deltas=mail_deltas,
                calendar_deltas=calendar_deltas,
            )
            if (mail_deltas or calendar_deltas)
            else None
        )
        get_logger(__name__).info(
            "outlook.sync_complete",
            doc_count=len(docs),
            skipped=skipped,
            mail_folders=len(mail_deltas),
            calendars=len(calendar_deltas),
        )
        return FullSyncResult(
            docs=tuple(docs),
            baseline_cursor=baseline_cursor,
            skipped_count=skipped,
        )

    @classmethod
    async def fetch_changes(
        cls,
        source: Source,
        cursor: str,
        run: ConnectorRun,
    ) -> AsyncIterator[SyncPage]:
        """Incremental Microsoft Graph delta replay with tombstones and cascade guards."""
        cfg = _parse_config(source.config)
        state = _decode_cursor(cursor)

        mailbox_email = await api.fetch_me_email(run.http)
        if not mailbox_email:
            raise ConnectorError(
                "outlook account profile missing email identity",
                code="outlook_identity_missing",
            )
        if mailbox_email.casefold() != state.mailbox:
            raise CursorExpiredError(
                "outlook mailbox identity changed — refusing cross-principal cursor reuse"
            )

        principals = (
            cls.map_acl(build_delegated_owner_acl(mailbox_email), run.acl_context)
            if run.acl_context is not None
            else frozenset()
        )
        mailbox_scope = f"mailbox:{mailbox_email.casefold()}"
        mail_deltas = dict(state.mail_deltas)
        calendar_deltas = dict(state.calendar_deltas)
        yielded_any = False
        reexamined = 0

        # --- Replay mail folder delta feeds ----------------------------------
        if cfg.include_mail:
            for folder_key in sorted(mail_deltas):
                current_url: str | None = mail_deltas[folder_key]
                for _ in range(_MAX_DELTA_PAGES):
                    assert current_url is not None
                    try:
                        items, next_link, delta_link = await api.list_messages_delta_page(
                            run.http,
                            delta_url=current_url,
                        )
                    except CursorExpiredError:
                        raise
                    except ConnectorError:
                        if not yielded_any:
                            raise
                        # Mid-replay fault after committing an earlier page: fail closed.
                        yield SyncPage(
                            upserts=(),
                            deleted_external_ids=frozenset(),
                            next_cursor=_encode_cursor(
                                mailbox=mailbox_email,
                                mail_deltas=mail_deltas,
                                calendar_deltas=calendar_deltas,
                            ),
                            stale_scope_ids=frozenset({mailbox_scope, f"folder:{folder_key}"}),
                            integrity=PageIntegrity.INCOMPLETE,
                        )
                        return

                    upserts: list[FetchedDoc] = []
                    deleted: set[str] = set()
                    stale_scopes: set[str] = set()
                    incomplete = False

                    for item in items:
                        reexamined += 1
                        if reexamined > _CASCADE_REFETCH_BUDGET:
                            incomplete = True
                            stale_scopes.add(mailbox_scope)
                            stale_scopes.add(f"folder:{folder_key}")
                            break
                        msg_id = item.get("id")
                        if not isinstance(msg_id, str) or not msg_id.strip():
                            incomplete = True
                            stale_scopes.add(f"folder:{folder_key}")
                            continue
                        if "@removed" in item:
                            deleted.add(f"mail:{msg_id}")
                            stale_scopes.add(f"folder:{folder_key}")
                            continue
                        parent_folder = item.get("parentFolderId")
                        if (
                            isinstance(parent_folder, str)
                            and parent_folder in cfg.exclude_folder_ids
                        ):
                            deleted.add(f"mail:{msg_id}")
                            stale_scopes.add(f"folder:{folder_key}")
                            continue
                        doc = _build_message_doc(
                            item,
                            folder_id=folder_key,
                            folder_name=folder_key,
                            mailbox_email=mailbox_email,
                            principals=principals,
                        )
                        if doc is not None:
                            upserts.append(doc)
                            if (
                                isinstance(parent_folder, str)
                                and folder_key != "_root"
                                and parent_folder != folder_key
                            ):
                                stale_scopes.add(f"folder:{folder_key}")
                                stale_scopes.add(f"folder:{parent_folder}")

                    if next_link is not None:
                        mail_deltas[folder_key] = next_link
                    elif delta_link is not None:
                        mail_deltas[folder_key] = delta_link

                    yield SyncPage(
                        upserts=tuple(upserts),
                        deleted_external_ids=frozenset(deleted),
                        next_cursor=_encode_cursor(
                            mailbox=mailbox_email,
                            mail_deltas=mail_deltas,
                            calendar_deltas=calendar_deltas,
                        ),
                        stale_scope_ids=frozenset(stale_scopes),
                        integrity=(
                            PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE
                        ),
                    )
                    yielded_any = True
                    if incomplete or next_link is None:
                        break
                    current_url = next_link

        # --- Replay calendar delta feeds -------------------------------------
        if cfg.include_calendar:
            for cal_key in sorted(calendar_deltas):
                current_url = calendar_deltas[cal_key]
                for _ in range(_MAX_DELTA_PAGES):
                    assert current_url is not None
                    try:
                        items, next_link, delta_link = await api.list_calendar_view_delta_page(
                            run.http,
                            delta_url=current_url,
                            timezone=cfg.timezone,
                        )
                    except CursorExpiredError:
                        raise
                    except ConnectorError:
                        if not yielded_any:
                            raise
                        yield SyncPage(
                            upserts=(),
                            deleted_external_ids=frozenset(),
                            next_cursor=_encode_cursor(
                                mailbox=mailbox_email,
                                mail_deltas=mail_deltas,
                                calendar_deltas=calendar_deltas,
                            ),
                            stale_scope_ids=frozenset({mailbox_scope, f"calendar:{cal_key}"}),
                            integrity=PageIntegrity.INCOMPLETE,
                        )
                        return

                    upserts = []
                    deleted = set()
                    stale_scopes = set()
                    incomplete = False

                    for item in items:
                        reexamined += 1
                        if reexamined > _CASCADE_REFETCH_BUDGET:
                            incomplete = True
                            stale_scopes.add(mailbox_scope)
                            stale_scopes.add(f"calendar:{cal_key}")
                            break
                        event_id = item.get("id")
                        if not isinstance(event_id, str) or not event_id.strip():
                            incomplete = True
                            stale_scopes.add(f"calendar:{cal_key}")
                            continue
                        if "@removed" in item or item.get("isCancelled") is True:
                            deleted.add(f"event:{cal_key}:{event_id}")
                            stale_scopes.add(f"calendar:{cal_key}")
                            continue
                        doc = _build_event_doc(
                            item,
                            calendar_id=cal_key,
                            calendar_name=cal_key,
                            mailbox_email=mailbox_email,
                            principals=principals,
                        )
                        if doc is not None:
                            upserts.append(doc)

                    if next_link is not None:
                        calendar_deltas[cal_key] = next_link
                    elif delta_link is not None:
                        calendar_deltas[cal_key] = delta_link

                    yield SyncPage(
                        upserts=tuple(upserts),
                        deleted_external_ids=frozenset(deleted),
                        next_cursor=_encode_cursor(
                            mailbox=mailbox_email,
                            mail_deltas=mail_deltas,
                            calendar_deltas=calendar_deltas,
                        ),
                        stale_scope_ids=frozenset(stale_scopes),
                        integrity=(
                            PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE
                        ),
                    )
                    yielded_any = True
                    if incomplete or next_link is None:
                        break
                    current_url = next_link

        if not yielded_any:
            yield SyncPage(
                upserts=(),
                deleted_external_ids=frozenset(),
                next_cursor=_encode_cursor(
                    mailbox=mailbox_email,
                    mail_deltas=mail_deltas,
                    calendar_deltas=calendar_deltas,
                ),
                stale_scope_ids=frozenset(),
                integrity=PageIntegrity.COMPLETE,
            )

    # --- Internal sync helpers -----------------------------------------------

    @classmethod
    async def _sync_mail(
        cls,
        http: httpx.AsyncClient,
        *,
        cfg: _OutlookConfig,
        mailbox_email: str,
        principals: frozenset[str],
    ) -> tuple[list[FetchedDoc], int, dict[str, str]]:
        folders = await api.list_mail_folders(http)
        excluded = set(cfg.exclude_folder_ids)
        allowed = set(cfg.folder_ids)

        selected_folders: list[tuple[str, str]] = []
        for folder in folders:
            fid = folder.get("id")
            if not isinstance(fid, str) or not fid.strip():
                continue
            if fid in excluded:
                continue
            if allowed and fid not in allowed:
                continue
            display = folder.get("displayName")
            name = display.strip() if isinstance(display, str) and display.strip() else fid
            selected_folders.append((fid, name))

        if not selected_folders and cfg.folder_ids:
            selected_folders = [(fid, fid) for fid in cfg.folder_ids]
        elif not selected_folders:
            selected_folders = [("_root", "Mailbox")]

        docs: list[FetchedDoc] = []
        skipped = 0
        deltas: dict[str, str] = {}

        for folder_id, folder_name in selected_folders:
            next_url: str | None = None
            target_folder = None if folder_id == "_root" else folder_id
            for _ in range(_MAX_DELTA_PAGES):
                items, next_link, delta_link = await api.list_messages_delta_page(
                    http,
                    folder_id=target_folder if next_url is None else None,
                    delta_url=next_url,
                )
                for item in items:
                    if "@removed" in item:
                        continue
                    if cfg.max_messages is not None and len(docs) >= cfg.max_messages:
                        skipped += 1
                        continue
                    doc = _build_message_doc(
                        item,
                        folder_id=folder_id,
                        folder_name=folder_name,
                        mailbox_email=mailbox_email,
                        principals=principals,
                    )
                    if doc is not None:
                        docs.append(doc)
                    else:
                        skipped += 1
                if delta_link is not None:
                    deltas[folder_id] = delta_link
                if next_link is None:
                    break
                next_url = next_link

        return docs, skipped, deltas

    @classmethod
    async def _sync_calendar(
        cls,
        http: httpx.AsyncClient,
        *,
        cfg: _OutlookConfig,
        mailbox_email: str,
        principals: frozenset[str],
    ) -> tuple[list[FetchedDoc], int, dict[str, str]]:
        calendars = await api.list_calendars(http)
        allowed = set(cfg.calendar_ids)

        selected_calendars: list[tuple[str, str]] = []
        for cal in calendars:
            cid = cal.get("id")
            if not isinstance(cid, str) or not cid.strip():
                continue
            if allowed and cid not in allowed:
                continue
            name_raw = cal.get("name")
            name = name_raw.strip() if isinstance(name_raw, str) and name_raw.strip() else cid
            selected_calendars.append((cid, name))

        if not selected_calendars and cfg.calendar_ids:
            selected_calendars = [(cid, cid) for cid in cfg.calendar_ids]
        elif not selected_calendars:
            selected_calendars = [("_primary", "Calendar")]

        now = datetime.now(UTC)
        start_dt = (now - timedelta(days=cfg.calendar_window_past_days)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        end_dt = (now + timedelta(days=cfg.calendar_window_future_days)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

        docs: list[FetchedDoc] = []
        skipped = 0
        deltas: dict[str, str] = {}

        for cal_id, cal_name in selected_calendars:
            next_url: str | None = None
            target_cal = None if cal_id == "_primary" else cal_id
            for _ in range(_MAX_DELTA_PAGES):
                items, next_link, delta_link = await api.list_calendar_view_delta_page(
                    http,
                    start_datetime=start_dt if next_url is None else None,
                    end_datetime=end_dt if next_url is None else None,
                    calendar_id=target_cal if next_url is None else None,
                    delta_url=next_url,
                    timezone=cfg.timezone,
                )
                for item in items:
                    if "@removed" in item or item.get("isCancelled") is True:
                        continue
                    if cfg.max_events is not None and len(docs) >= cfg.max_events:
                        skipped += 1
                        continue
                    doc = _build_event_doc(
                        item,
                        calendar_id=cal_id,
                        calendar_name=cal_name,
                        mailbox_email=mailbox_email,
                        principals=principals,
                    )
                    if doc is not None:
                        docs.append(doc)
                    else:
                        skipped += 1
                if delta_link is not None:
                    deltas[cal_id] = delta_link
                if next_link is None:
                    break
                next_url = next_link

        return docs, skipped, deltas


__all__ = (
    "OutlookConnector",
    "sanitize_outlook_text",
    "sanitize_outlook_weblink",
)
