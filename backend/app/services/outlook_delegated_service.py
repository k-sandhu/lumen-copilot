"""User-bound delegated Outlook session & read-only Graph adapter (Issue #957).

Bridges the governed conversational Outlook tools (``outlook_search_mail``,
``outlook_read_thread``, ``outlook_list_events``) to Microsoft Graph v1.0 over
a host-pinned, authenticated :class:`httpx.AsyncClient` built by
:func:`~app.connectors.oauth.build_authenticated_client`.

Security invariants enforced structurally:

* **Single-principal binding (INV-1 / INV-2)** — bound at construction to one
  ``(tenant_id, user_id, account_email)``. Every read method takes the calling
  :class:`~app.auth.principal.Principal` and rejects any mismatch (cross-tenant
  OR same-tenant colleague) *before* touching the HTTP client.
* **Revocation / disconnect** — :meth:`disconnect` immediately marks the
  connection disconnected, invalidates active state, and closes the underlying
  client; every subsequent call fails closed without dialling Graph.
* **Refresh** — :meth:`refresh` exchanges a refresh token via
  :func:`~app.connectors.oauth.refresh_access_token` and swaps in a fresh
  host-pinned client; a dead grant (:class:`OAuthGrantDeadError`) marks the
  session ``expired`` and disconnects it fail-closed.
* **Read-only only** — exposes folder browsing, mail search, thread reading,
  attachment **metadata** listing, and calendar window queries. No send,
  forward, delete, attachment download, or calendar mutation method exists.
* **Audit & log hygiene (INV-6)** — never logs email bodies, snippets, subjects,
  or OAuth tokens; only tenant/user IDs, operation name, status, and counts.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote
from uuid import UUID

import httpx

from app.auth.principal import Principal
from app.connectors.base import ConnectorError
from app.connectors.oauth import (
    OAuthExchangeError,
    OAuthGrantDeadError,
    build_authenticated_client,
    refresh_access_token,
)
from app.connectors.outlook import api
from app.connectors.outlook.connector import (
    OutlookConnector,
    sanitize_outlook_text,
    sanitize_outlook_weblink,
)
from app.core.logging import get_logger
from app.services.tools.types import (
    OutlookAttachmentMeta,
    OutlookCalendarEvent,
    OutlookConnectionStatus,
    OutlookFolderItem,
    OutlookMailSummary,
    OutlookThreadMessage,
    OutlookThreadResult,
)

log = get_logger(__name__)

# Hard bounds on returned content per call (Issue #957 AC-2).
MAX_FOLDERS = 50
MAX_SEARCH_RESULTS = 25
MAX_THREAD_MESSAGES = 20
MAX_EVENTS = 50
MAX_ATTACHMENTS_PER_MESSAGE = 25
MAX_SNIPPET_CHARS = 400
MAX_MESSAGE_BODY_CHARS = 2500
MAX_EVENT_PREVIEW_CHARS = 500
DEFAULT_TURN_CALL_BUDGET = 20
_DEFAULT_CLIENT_TIMEOUT_SECONDS = 15.0


class OutlookDelegatedError(Exception):
    """Base typed error for delegated Outlook session operations (vendor-free)."""

    def __init__(self, detail: str, *, code: str = "outlook_error") -> None:
        self.detail = detail
        self.code = code
        super().__init__(detail)


class OutlookPrincipalMismatchError(OutlookDelegatedError):
    """Caller principal does not match the delegated connection's bound owner."""

    def __init__(self) -> None:
        super().__init__(
            "Delegated Outlook connection belongs to a different user.",
            code="outlook_principal_mismatch",
        )


class OutlookDisconnectedError(OutlookDelegatedError):
    """Delegated Outlook connection has been disconnected or revoked."""

    def __init__(self, *, expired: bool = False) -> None:
        if expired:
            super().__init__(
                "Your Outlook connection has expired. Reconnect Outlook to continue.",
                code="outlook_token_expired",
            )
        else:
            super().__init__(
                "Your Outlook connection is disconnected. Reconnect Outlook to use it.",
                code="outlook_disconnected",
            )


class OutlookTurnBudgetError(OutlookDelegatedError):
    """Per-turn delegated Graph call budget exhausted."""

    def __init__(self) -> None:
        super().__init__(
            "Outlook query budget for this turn has been reached.",
            code="outlook_turn_budget_exhausted",
        )


def _format_address(recipient: object) -> str:
    if not isinstance(recipient, Mapping):
        return ""
    addr = recipient.get("emailAddress")
    if not isinstance(addr, Mapping):
        return ""
    email = addr.get("address")
    name = addr.get("name")
    email_str = sanitize_outlook_text(email, max_chars=256) if isinstance(email, str) else ""
    name_str = sanitize_outlook_text(name, max_chars=256) if isinstance(name, str) else ""
    if name_str and email_str and name_str.casefold() != email_str.casefold():
        return f"{name_str} <{email_str}>"
    return email_str or name_str


def _format_addresses(raw: object, *, limit: int = 20) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    result: list[str] = []
    for entry in raw[:limit]:
        formatted = _format_address(entry)
        if formatted:
            result.append(formatted)
    return tuple(result)


def _extract_body(item: Mapping[str, Any], *, max_chars: int) -> str:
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


def _sort_key_received(msg: Mapping[str, Any]) -> str:
    raw = msg.get("receivedDateTime")
    return raw if isinstance(raw, str) else ""


def _safe_meeting_url(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidate = raw.strip()
    if candidate.startswith("https://") and "@" not in candidate.split("/", 3)[2]:
        return candidate[:512]
    return None


class DelegatedOutlookSession:
    """Per-user delegated Outlook session satisfying :class:`OutlookDelegatedReader`.

    Holds a host-pinned, authenticated :class:`httpx.AsyncClient` created via
    :func:`build_authenticated_client` (the raw access token stays inside the
    transport, never readable on client headers or logged).
    """

    def __init__(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        account_email: str,
        http: httpx.AsyncClient,
        default_timezone: str = "UTC",
        max_calls_per_turn: int = DEFAULT_TURN_CALL_BUDGET,
        inner_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._tenant_id = tenant_id
        self._user_id = user_id
        self._account_email = account_email.strip()
        self._http: httpx.AsyncClient | None = http
        self._default_timezone = default_timezone.strip() or "UTC"
        self._max_calls_per_turn = max(1, max_calls_per_turn)
        self._calls_used = 0
        self._disconnected = False
        self._expired = False
        self._connected_at = datetime.now(UTC)
        self._inner_transport = inner_transport

    @classmethod
    def from_access_token(
        cls,
        *,
        tenant_id: UUID,
        user_id: UUID,
        account_email: str,
        access_token: str,
        default_timezone: str = "UTC",
        max_calls_per_turn: int = DEFAULT_TURN_CALL_BUDGET,
        timeout: float = _DEFAULT_CLIENT_TIMEOUT_SECONDS,
        inner_transport: httpx.AsyncBaseTransport | None = None,
    ) -> DelegatedOutlookSession:
        """Construct a session with a host-pinned authenticated Graph client."""
        http = build_authenticated_client(
            OutlookConnector.oauth_spec(),
            access_token=access_token,
            timeout=timeout,
            inner_transport=inner_transport,
        )
        return cls(
            tenant_id=tenant_id,
            user_id=user_id,
            account_email=account_email,
            http=http,
            default_timezone=default_timezone,
            max_calls_per_turn=max_calls_per_turn,
            inner_transport=inner_transport,
        )

    def _assert_principal(self, principal: Principal) -> None:
        if principal.tenant_id != self._tenant_id or principal.user_id != self._user_id:
            log.warning(
                "outlook.delegated_principal_mismatch",
                bound_tenant_id=str(self._tenant_id),
                caller_tenant_id=str(principal.tenant_id),
                caller_user_id=str(principal.user_id),
            )
            raise OutlookPrincipalMismatchError()

    def _require_active_http(self, principal: Principal) -> httpx.AsyncClient:
        self._assert_principal(principal)
        if self._expired:
            raise OutlookDisconnectedError(expired=True)
        if self._disconnected or self._http is None:
            raise OutlookDisconnectedError(expired=False)
        if self._calls_used >= self._max_calls_per_turn:
            raise OutlookTurnBudgetError()
        self._calls_used += 1
        return self._http

    def reset_turn_budget(self) -> None:
        """Reset the per-turn call counter at the start of a new opted-in turn."""
        self._calls_used = 0

    def status(self, principal: Principal) -> OutlookConnectionStatus:
        """Report connection status for ``principal`` without making network calls."""
        if principal.tenant_id != self._tenant_id or principal.user_id != self._user_id:
            return OutlookConnectionStatus(
                connected=False,
                status="principal_mismatch",
                account_email=None,
                timezone="UTC",
            )
        if self._expired:
            return OutlookConnectionStatus(
                connected=False,
                status="expired",
                account_email=self._account_email,
                timezone=self._default_timezone,
            )
        if self._disconnected or self._http is None:
            return OutlookConnectionStatus(
                connected=False,
                status="disconnected",
                account_email=None,
                timezone=self._default_timezone,
            )
        return OutlookConnectionStatus(
            connected=True,
            status="connected",
            account_email=self._account_email,
            timezone=self._default_timezone,
        )

    async def disconnect(self, *, principal: Principal | None = None) -> None:
        """Revoke/disconnect this delegated session and close its HTTP client."""
        if principal is not None:
            self._assert_principal(principal)
        self._disconnected = True
        client = self._http
        self._http = None
        if client is not None:
            await client.aclose()
        log.info(
            "outlook.delegated_disconnected",
            tenant_id=str(self._tenant_id),
            user_id=str(self._user_id),
        )

    async def refresh(
        self,
        *,
        principal: Principal,
        refresh_token: str,
        token_http: httpx.AsyncClient,
        client_timeout_seconds: float = _DEFAULT_CLIENT_TIMEOUT_SECONDS,
    ) -> str | None:
        """Refresh the delegated access token for the bound owner.

        Returns the rotated refresh token (if Microsoft issued a new one) for
        the caller to persist in the vault — never stored or logged here. On
        :class:`OAuthGrantDeadError`, marks the session ``expired`` and
        disconnects it fail-closed.
        """
        self._assert_principal(principal)
        if self._disconnected and not self._expired:
            raise OutlookDisconnectedError(expired=False)
        spec = OutlookConnector.oauth_spec()
        try:
            tokens = await refresh_access_token(
                token_http,
                spec,
                refresh_token=refresh_token,
            )
        except OAuthGrantDeadError as exc:
            self._expired = True
            await self.disconnect()
            raise OutlookDisconnectedError(expired=True) from exc
        except OAuthExchangeError as exc:
            raise OutlookDelegatedError(
                "Unable to refresh Outlook authorization.",
                code="outlook_refresh_failed",
            ) from exc

        old_client = self._http
        self._http = build_authenticated_client(
            spec,
            access_token=tokens.access_token,
            timeout=client_timeout_seconds,
            inner_transport=self._inner_transport,
        )
        self._disconnected = False
        self._expired = False
        if old_client is not None:
            await old_client.aclose()
        log.info(
            "outlook.delegated_refreshed",
            tenant_id=str(self._tenant_id),
            user_id=str(self._user_id),
        )
        return tokens.refresh_token

    async def list_folders(
        self, *, principal: Principal, limit: int = 25
    ) -> tuple[OutlookFolderItem, ...]:
        http = self._require_active_http(principal)
        bounded = max(1, min(limit, MAX_FOLDERS))
        try:
            raw_folders = await api.list_mail_folders(http)
        except ConnectorError as exc:
            raise OutlookDelegatedError(exc.detail, code=exc.code) from exc

        items: list[OutlookFolderItem] = []
        for entry in raw_folders[:bounded]:
            fid = entry.get("id")
            if not isinstance(fid, str) or not fid.strip():
                continue
            name_raw = entry.get("displayName")
            name = (
                sanitize_outlook_text(name_raw, max_chars=128)
                if isinstance(name_raw, str) and name_raw.strip()
                else fid
            )
            total = entry.get("totalItemCount")
            unread = entry.get("unreadItemCount")
            items.append(
                OutlookFolderItem(
                    folder_id=fid.strip(),
                    display_name=name,
                    total_item_count=total if isinstance(total, int) and total >= 0 else 0,
                    unread_item_count=unread if isinstance(unread, int) and unread >= 0 else 0,
                )
            )
        log.info(
            "outlook.delegated_list_folders",
            tenant_id=str(self._tenant_id),
            user_id=str(self._user_id),
            result_count=len(items),
        )
        return tuple(items)

    async def search_mail(
        self,
        *,
        principal: Principal,
        query: str | None,
        folder_id: str | None,
        limit: int,
    ) -> tuple[OutlookMailSummary, ...]:
        http = self._require_active_http(principal)
        bounded = max(1, min(limit, MAX_SEARCH_RESULTS))
        try:
            raw_messages = await api.search_messages(
                http,
                query=query,
                folder_id=folder_id,
                limit=bounded,
            )
        except ConnectorError as exc:
            raise OutlookDelegatedError(exc.detail, code=exc.code) from exc

        summaries: list[OutlookMailSummary] = []
        for msg in raw_messages[:bounded]:
            mid = msg.get("id")
            if not isinstance(mid, str) or not mid.strip():
                continue
            conv_raw = msg.get("conversationId")
            conv_id = conv_raw.strip() if isinstance(conv_raw, str) and conv_raw.strip() else mid
            subj_raw = msg.get("subject")
            subject = (
                sanitize_outlook_text(subj_raw, max_chars=240)
                if isinstance(subj_raw, str) and subj_raw.strip()
                else "(No Subject)"
            )
            received = msg.get("receivedDateTime")
            received_str = received.strip() if isinstance(received, str) else ""
            preview = msg.get("bodyPreview")
            snippet = (
                sanitize_outlook_text(preview, max_chars=MAX_SNIPPET_CHARS)
                if isinstance(preview, str)
                else ""
            )
            fallback_url = f"https://outlook.office.com/mail/id/{quote(mid, safe='')}"
            web_link = sanitize_outlook_weblink(msg.get("webLink"), fallback=fallback_url)
            parent = msg.get("parentFolderId")
            summaries.append(
                OutlookMailSummary(
                    message_id=mid.strip(),
                    conversation_id=conv_id,
                    subject=subject,
                    sender=_format_address(msg.get("from")),
                    recipients=_format_addresses(msg.get("toRecipients")),
                    received_at=received_str,
                    snippet=snippet,
                    web_link=web_link,
                    folder_id=(
                        parent.strip() if isinstance(parent, str) and parent.strip() else None
                    ),
                    has_attachments=msg.get("hasAttachments") is True,
                )
            )
        log.info(
            "outlook.delegated_search_mail",
            tenant_id=str(self._tenant_id),
            user_id=str(self._user_id),
            has_query=bool(query and query.strip()),
            folder_scoped=bool(folder_id),
            result_count=len(summaries),
        )
        return tuple(summaries)

    async def read_thread(
        self,
        *,
        principal: Principal,
        conversation_id: str | None,
        message_id: str | None,
        max_messages: int,
    ) -> OutlookThreadResult:
        http = self._require_active_http(principal)
        bounded = max(1, min(max_messages, MAX_THREAD_MESSAGES))

        resolved_conv_id = conversation_id.strip() if conversation_id else None
        raw_messages: list[dict[str, Any]] = []
        try:
            if resolved_conv_id:
                raw_messages = await api.list_conversation_messages(
                    http,
                    conversation_id=resolved_conv_id,
                    limit=bounded + 1,
                )
            elif message_id:
                single = await api.get_message(http, message_id=message_id.strip())
                if single is not None:
                    conv_val = single.get("conversationId")
                    if isinstance(conv_val, str) and conv_val.strip():
                        resolved_conv_id = conv_val.strip()
                        raw_messages = await api.list_conversation_messages(
                            http,
                            conversation_id=resolved_conv_id,
                            limit=bounded + 1,
                        )
                    if not raw_messages:
                        raw_messages = [single]
                        resolved_conv_id = resolved_conv_id or message_id.strip()
        except ConnectorError as exc:
            raise OutlookDelegatedError(exc.detail, code=exc.code) from exc

        truncated = len(raw_messages) > bounded
        ordered = sorted(raw_messages[:bounded], key=_sort_key_received)

        messages: list[OutlookThreadMessage] = []
        attachment_count = 0
        for msg in ordered:
            mid = msg.get("id")
            if not isinstance(mid, str) or not mid.strip():
                continue
            conv_raw = msg.get("conversationId")
            cid = (
                conv_raw.strip()
                if isinstance(conv_raw, str) and conv_raw.strip()
                else (resolved_conv_id or mid)
            )
            subj_raw = msg.get("subject")
            subject = (
                sanitize_outlook_text(subj_raw, max_chars=240)
                if isinstance(subj_raw, str) and subj_raw.strip()
                else "(No Subject)"
            )
            received = msg.get("receivedDateTime")
            received_str = received.strip() if isinstance(received, str) else ""
            body = _extract_body(msg, max_chars=MAX_MESSAGE_BODY_CHARS)
            fallback_url = f"https://outlook.office.com/mail/id/{quote(mid, safe='')}"
            web_link = sanitize_outlook_weblink(msg.get("webLink"), fallback=fallback_url)

            attachments: list[OutlookAttachmentMeta] = []
            if msg.get("hasAttachments") is True:
                try:
                    raw_atts = await api.list_message_attachments(
                        http,
                        message_id=mid.strip(),
                        limit=MAX_ATTACHMENTS_PER_MESSAGE,
                    )
                except ConnectorError:
                    raw_atts = []
                for att in raw_atts[:MAX_ATTACHMENTS_PER_MESSAGE]:
                    aid = att.get("id")
                    name_raw = att.get("name")
                    if not isinstance(aid, str) or not aid.strip():
                        continue
                    att_name = (
                        sanitize_outlook_text(name_raw, max_chars=200)
                        if isinstance(name_raw, str) and name_raw.strip()
                        else "attachment"
                    )
                    ctype = att.get("contentType")
                    size = att.get("size")
                    attachments.append(
                        OutlookAttachmentMeta(
                            attachment_id=aid.strip(),
                            name=att_name,
                            content_type=(
                                sanitize_outlook_text(ctype, max_chars=128)
                                if isinstance(ctype, str) and ctype.strip()
                                else "application/octet-stream"
                            ),
                            size_bytes=size if isinstance(size, int) and size >= 0 else 0,
                            is_inline=att.get("isInline") is True,
                        )
                    )
                attachment_count += len(attachments)

            messages.append(
                OutlookThreadMessage(
                    message_id=mid.strip(),
                    conversation_id=cid,
                    subject=subject,
                    sender=_format_address(msg.get("from")),
                    to_recipients=_format_addresses(msg.get("toRecipients")),
                    cc_recipients=_format_addresses(msg.get("ccRecipients")),
                    received_at=received_str,
                    body=body,
                    web_link=web_link,
                    attachments=tuple(attachments),
                )
            )

        log.info(
            "outlook.delegated_read_thread",
            tenant_id=str(self._tenant_id),
            user_id=str(self._user_id),
            message_count=len(messages),
            attachment_meta_count=attachment_count,
            truncated=truncated,
        )
        return OutlookThreadResult(
            conversation_id=resolved_conv_id or (message_id or ""),
            messages=tuple(messages),
            truncated=truncated,
        )

    async def list_events(
        self,
        *,
        principal: Principal,
        start_datetime: str,
        end_datetime: str,
        timezone: str,
        calendar_id: str | None,
        limit: int,
    ) -> tuple[OutlookCalendarEvent, ...]:
        http = self._require_active_http(principal)
        bounded = max(1, min(limit, MAX_EVENTS))
        effective_tz = timezone.strip() if timezone and timezone.strip() else self._default_timezone
        try:
            raw_events = await api.list_calendar_view(
                http,
                start_datetime=start_datetime,
                end_datetime=end_datetime,
                calendar_id=calendar_id,
                timezone=effective_tz,
                limit=bounded,
            )
        except ConnectorError as exc:
            raise OutlookDelegatedError(exc.detail, code=exc.code) from exc

        events: list[OutlookCalendarEvent] = []
        for entry in raw_events[:bounded]:
            if entry.get("isCancelled") is True:
                continue
            eid = entry.get("id")
            if not isinstance(eid, str) or not eid.strip():
                continue
            subj_raw = entry.get("subject")
            subject = (
                sanitize_outlook_text(subj_raw, max_chars=240)
                if isinstance(subj_raw, str) and subj_raw.strip()
                else "(No Title)"
            )
            start_obj = entry.get("start")
            end_obj = entry.get("end")
            raw_start = start_obj.get("dateTime") if isinstance(start_obj, Mapping) else None
            start_str = (
                sanitize_outlook_text(raw_start, max_chars=64) if isinstance(raw_start, str) else ""
            )
            raw_end = end_obj.get("dateTime") if isinstance(end_obj, Mapping) else None
            end_str = (
                sanitize_outlook_text(raw_end, max_chars=64) if isinstance(raw_end, str) else ""
            )
            raw_tz = start_obj.get("timeZone") if isinstance(start_obj, Mapping) else None
            event_tz = (
                sanitize_outlook_text(raw_tz, max_chars=64)
                if isinstance(raw_tz, str)
                else effective_tz
            )
            loc_obj = entry.get("location")
            raw_loc = loc_obj.get("displayName") if isinstance(loc_obj, Mapping) else None
            location = (
                sanitize_outlook_text(raw_loc, max_chars=240) if isinstance(raw_loc, str) else ""
            )
            sens_raw = entry.get("sensitivity")
            sensitivity = (
                sanitize_outlook_text(sens_raw, max_chars=32)
                if isinstance(sens_raw, str) and sens_raw.strip()
                else "normal"
            )
            preview = _extract_body(entry, max_chars=MAX_EVENT_PREVIEW_CHARS)
            fallback_url = f"https://outlook.office.com/calendar/item/{quote(eid, safe='')}"
            web_link = sanitize_outlook_weblink(entry.get("webLink"), fallback=fallback_url)
            events.append(
                OutlookCalendarEvent(
                    event_id=eid.strip(),
                    subject=subject,
                    start=start_str,
                    end=end_str,
                    timezone=event_tz,
                    location=location,
                    organizer=_format_address(entry.get("organizer")),
                    attendees=_format_addresses(entry.get("attendees")),
                    is_all_day=entry.get("isAllDay") is True,
                    sensitivity=sensitivity,
                    preview=preview,
                    web_link=web_link,
                    online_meeting_url=_safe_meeting_url(entry.get("onlineMeetingUrl")),
                )
            )
        log.info(
            "outlook.delegated_list_events",
            tenant_id=str(self._tenant_id),
            user_id=str(self._user_id),
            timezone=effective_tz,
            result_count=len(events),
        )
        return tuple(events)


__all__ = (
    "DEFAULT_TURN_CALL_BUDGET",
    "DelegatedOutlookSession",
    "MAX_ATTACHMENTS_PER_MESSAGE",
    "MAX_EVENTS",
    "MAX_EVENT_PREVIEW_CHARS",
    "MAX_FOLDERS",
    "MAX_MESSAGE_BODY_CHARS",
    "MAX_SEARCH_RESULTS",
    "MAX_SNIPPET_CHARS",
    "MAX_THREAD_MESSAGES",
    "OutlookDelegatedError",
    "OutlookDisconnectedError",
    "OutlookPrincipalMismatchError",
    "OutlookTurnBudgetError",
)
