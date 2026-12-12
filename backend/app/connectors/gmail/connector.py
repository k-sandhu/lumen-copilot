"""The Gmail connector — read-only threads, attachments, historyId sync & mailbox ACL.

Issue #1147, ADR-0019 §2/§3/§5. The single module boundary that talks to Google
Gmail (ADR-0004): plain httpx against Gmail REST API v1 over the framework's
guarded, authenticated ``run.http`` — no Google SDK, no vault/DB/config-secret
access from connector code (ADR-0019 §4 prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Google OAuth 2.0 read-only Gmail endpoints + pinned host
  set (``accounts.google.com``, ``oauth2.googleapis.com``,
  ``gmail.googleapis.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe
  (``GET /gmail/v1/users/me/profile``);
* ``sync(source, run)`` — full read-only enumeration of configured mailbox
  threads (label-filtered, grouped with Subject/From/To/Cc/Date headers, Gmail
  deep links, and bounded attachment extraction), capturing the baseline
  ``historyId`` **before** enumeration begins;
* ``fetch_changes(source, cursor, run)`` — incremental ``history.list`` replay
  yielding atomic :class:`SyncPage` batches, handling deleted messages/threads,
  label-filter membership transitions, HTTP 404 expired ``historyId`` →
  :class:`CursorExpiredError`, scope invalidation via ``stale_scope_ids``, and
  fail-closed ``PageIntegrity.INCOMPLETE`` on thread-fetch failure or budget
  exhaustion;
* ``map_acl(raw, ctx)`` — pure, fail-closed mailbox-owner ACL mapper
  (:mod:`app.connectors.gmail.acl`). Every synced thread is strictly restricted
  to the authenticated mailbox owner's attested Lumen principal (INV-2).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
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
from app.connectors.gmail import api
from app.connectors.gmail.acl import build_mailbox_owner_acl
from app.connectors.gmail.acl import map_acl as _map_acl_impl
from app.connectors.oauth import OAuthSpec
from app.core.logging import get_logger
from app.domain.entities import Source

# Validation patterns for Gmail label IDs and historyIds.
_LABEL_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_HISTORY_ID_RE = re.compile(r"^[0-9]{1,32}$")

# Whitespace normalization for extracted HTML/plain email bodies.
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
        "text/csv",
    }
)

# Default labels excluded unless include_spam_trash=True.
_DEFAULT_EXCLUDED_LABELS = frozenset({"SPAM", "TRASH"})

# HTML tags whose contents are never readable email prose.
_SKIP_HTML_TAGS = frozenset({"script", "style", "head", "noscript", "template", "svg"})
_BLOCK_HTML_TAGS = frozenset(
    {"p", "div", "br", "li", "tr", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6"}
)

# Bounded MIME traversal depth and per-thread attachment cap.
_MAX_MIME_DEPTH = 16
_MAX_ATTACHMENTS_PER_THREAD = 20

# Upper bound on configured max_threads.
_MAX_CONFIG_THREADS = 10_000
_MAX_QUERY_LEN = 500

# Incremental re-examination budget per run (ADR-0019 §3): more changed threads
# than this in one incremental replay ⇒ PageIntegrity.INCOMPLETE (fail closed).
_CASCADE_REFETCH_BUDGET = 200

# Cursor schema version.
_CURSOR_VERSION = 1

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "label_ids",
        "exclude_label_ids",
        "query",
        "include_attachments",
        "include_spam_trash",
        "max_threads",
        "collection_id",
    }
)


@dataclass(frozen=True, slots=True)
class _GmailConfig:
    """Validated Gmail source configuration."""

    label_ids: tuple[str, ...]
    exclude_label_ids: tuple[str, ...]
    query: str | None
    include_attachments: bool
    include_spam_trash: bool
    max_threads: int | None

    @property
    def effective_excluded_labels(self) -> frozenset[str]:
        excluded = set(self.exclude_label_ids)
        if not self.include_spam_trash:
            excluded |= _DEFAULT_EXCLUDED_LABELS
        return frozenset(excluded)


@dataclass(frozen=True, slots=True)
class _CursorState:
    """Decoded Gmail incremental cursor."""

    history_id: str
    mailbox: str | None
    page_token: str | None = None


@dataclass(frozen=True, slots=True)
class _AttachmentDescriptor:
    """Metadata for one attachment discovered inside a Gmail message."""

    message_id: str
    attachment_id: str
    filename: str
    mime_type: str
    declared_size: int | None
    modified_at: datetime | None


class _EmailHtmlExtractor(HTMLParser):
    """Call-local HTML-to-text extractor for HTML-only Gmail messages."""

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


def extract_email_html(html: str) -> str:
    """Convert an HTML email part into clean readable plain text."""
    if not html:
        return ""
    parser = _EmailHtmlExtractor()
    parser.feed(html)
    parser.close()
    return _normalize_ws(parser.text())


def _parse_label_list(raw: object, *, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConnectorConfigError(f"{field_name} must be a list of Gmail label IDs")
    seen: set[str] = set()
    normalized: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ConnectorConfigError(f"each {field_name} entry must be a string")
        label = item.strip()
        if not _LABEL_ID_RE.match(label):
            raise ConnectorConfigError(f"invalid Gmail label ID {item!r} in {field_name}")
        if label not in seen:
            seen.add(label)
            normalized.append(label)
    return tuple(normalized)


def _parse_config(config: Mapping[str, object]) -> _GmailConfig:
    """Validate and parse Gmail connector config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown gmail config keys: {', '.join(unknown)}")

    label_ids = _parse_label_list(config.get("label_ids"), field_name="label_ids")
    exclude_label_ids = _parse_label_list(
        config.get("exclude_label_ids"), field_name="exclude_label_ids"
    )
    overlap = sorted(set(label_ids) & set(exclude_label_ids))
    if overlap:
        raise ConnectorConfigError(
            f"label_ids and exclude_label_ids cannot overlap: {', '.join(overlap)}"
        )

    raw_query = config.get("query")
    query: str | None = None
    if raw_query is not None:
        if not isinstance(raw_query, str):
            raise ConnectorConfigError("query must be a string")
        if any(ch in raw_query for ch in ("\r", "\n", "\x00")):
            raise ConnectorConfigError("query must not contain control characters")
        trimmed = raw_query.strip()
        if len(trimmed) > _MAX_QUERY_LEN:
            raise ConnectorConfigError(f"query exceeds maximum length of {_MAX_QUERY_LEN}")
        query = trimmed or None

    include_attachments = config.get("include_attachments", True)
    if not isinstance(include_attachments, bool):
        raise ConnectorConfigError("include_attachments must be a boolean")

    include_spam_trash = config.get("include_spam_trash", False)
    if not isinstance(include_spam_trash, bool):
        raise ConnectorConfigError("include_spam_trash must be a boolean")

    raw_max_threads = config.get("max_threads")
    max_threads: int | None = None
    if raw_max_threads is not None:
        if isinstance(raw_max_threads, bool) or not isinstance(raw_max_threads, int):
            raise ConnectorConfigError("max_threads must be a positive integer")
        if raw_max_threads < 1 or raw_max_threads > _MAX_CONFIG_THREADS:
            raise ConnectorConfigError(f"max_threads must be between 1 and {_MAX_CONFIG_THREADS}")
        max_threads = raw_max_threads

    return _GmailConfig(
        label_ids=label_ids,
        exclude_label_ids=exclude_label_ids,
        query=query,
        include_attachments=include_attachments,
        include_spam_trash=include_spam_trash,
        max_threads=max_threads,
    )


def _encode_cursor(
    *,
    history_id: str,
    mailbox: str,
    page_token: str | None = None,
) -> str:
    payload: dict[str, object] = {
        "v": _CURSOR_VERSION,
        "history_id": history_id,
        "mailbox": mailbox.casefold(),
    }
    if page_token is not None:
        payload["page_token"] = page_token
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _decode_cursor(cursor: str) -> _CursorState:
    """Decode and validate a Gmail cursor; raises CursorExpiredError if malformed."""
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("gmail cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("gmail cursor version mismatch")
    history_id = parsed.get("history_id")
    if not isinstance(history_id, str) or not _HISTORY_ID_RE.match(history_id):
        raise CursorExpiredError("gmail cursor missing valid history_id")
    mailbox = parsed.get("mailbox")
    if mailbox is not None and (not isinstance(mailbox, str) or not mailbox.strip()):
        raise CursorExpiredError("gmail cursor has invalid mailbox binding")
    page_token = parsed.get("page_token")
    if page_token is not None and (not isinstance(page_token, str) or not page_token):
        raise CursorExpiredError("gmail cursor has invalid page_token")
    return _CursorState(
        history_id=history_id,
        mailbox=mailbox.casefold() if isinstance(mailbox, str) else None,
        page_token=page_token,
    )


def _thread_deep_link(thread_id: str) -> str:
    return f"https://mail.google.com/mail/u/0/#all/{quote(thread_id, safe='')}"


def _extract_headers(payload: Mapping[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    raw_headers = payload.get("headers")
    if not isinstance(raw_headers, list):
        return headers
    for entry in raw_headers:
        if not isinstance(entry, Mapping):
            continue
        name = entry.get("name")
        value = entry.get("value")
        if isinstance(name, str) and isinstance(value, str):
            key = name.strip().lower()
            if key and key not in headers:
                headers[key] = value.strip()
    return headers


def _message_modified_at(message: Mapping[str, Any], headers: Mapping[str, str]) -> datetime | None:
    internal = message.get("internalDate")
    if isinstance(internal, str | int):
        try:
            ms = int(internal)
            return datetime.fromtimestamp(ms / 1000.0, tz=UTC)
        except (ValueError, OverflowError, OSError):
            pass
    date_header = headers.get("date")
    if date_header:
        try:
            parsed = parsedate_to_datetime(date_header)
        except (TypeError, ValueError, IndexError):
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return None


def _decode_part_text(body: Mapping[str, Any]) -> str:
    raw = body.get("data")
    if not isinstance(raw, str) or not raw:
        return ""
    try:
        decoded = api.decode_base64url(raw)
    except ConnectorError:
        return ""
    return decoded.decode("utf-8", errors="replace")


def _walk_mime_parts(
    part: Mapping[str, Any],
    *,
    message_id: str,
    modified_at: datetime | None,
    plain_chunks: list[str],
    html_chunks: list[str],
    attachments: list[_AttachmentDescriptor],
    depth: int = 0,
) -> None:
    """Recursively extract plain/HTML body parts and attachment descriptors."""
    if depth > _MAX_MIME_DEPTH:
        return
    mime = str(part.get("mimeType") or "").split(";", 1)[0].strip().lower()
    filename_raw = part.get("filename")
    filename = filename_raw.strip() if isinstance(filename_raw, str) else ""
    body = part.get("body")
    body_map = body if isinstance(body, Mapping) else {}
    att_id = body_map.get("attachmentId")

    if filename and isinstance(att_id, str) and att_id:
        raw_size = body_map.get("size")
        declared_size = (
            raw_size if isinstance(raw_size, int) and not isinstance(raw_size, bool) else None
        )
        attachments.append(
            _AttachmentDescriptor(
                message_id=message_id,
                attachment_id=att_id,
                filename=filename,
                mime_type=mime,
                declared_size=declared_size,
                modified_at=modified_at,
            )
        )
        return

    if mime == "text/plain" and not filename:
        text = _normalize_ws(_decode_part_text(body_map))
        if text:
            plain_chunks.append(text)
    elif mime == "text/html" and not filename:
        text = extract_email_html(_decode_part_text(body_map))
        if text:
            html_chunks.append(text)

    children = part.get("parts")
    if isinstance(children, list):
        for child in children:
            if isinstance(child, Mapping):
                _walk_mime_parts(
                    child,
                    message_id=message_id,
                    modified_at=modified_at,
                    plain_chunks=plain_chunks,
                    html_chunks=html_chunks,
                    attachments=attachments,
                    depth=depth + 1,
                )


def _message_labels(message: Mapping[str, Any]) -> frozenset[str]:
    raw = message.get("labelIds")
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(lbl for lbl in raw if isinstance(lbl, str) and lbl)


def _message_sort_key(message: Mapping[str, Any]) -> tuple[int, str]:
    internal = message.get("internalDate")
    try:
        ts = int(internal) if isinstance(internal, str | int) else 0
    except ValueError:
        ts = 0
    return (ts, str(message.get("id") or ""))


def _extract_profile_identity(profile: Mapping[str, Any]) -> tuple[str, str]:
    email = profile.get("emailAddress")
    if not isinstance(email, str) or not email.strip():
        raise ConnectorError("gmail profile returned no emailAddress", code="gmail_api_error")
    history_id = profile.get("historyId")
    history_str = str(history_id).strip() if history_id is not None else ""
    if not _HISTORY_ID_RE.match(history_str):
        raise ConnectorError("gmail profile returned no valid historyId", code="gmail_api_error")
    return email.strip(), history_str


@dataclass(frozen=True, eq=False, repr=False)
class GmailConnector:
    """The managed read-only Gmail connector (Issue #1147, ADR-0019)."""

    name = "gmail"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalize Gmail source config (INV-8; → 422 on error)."""
        cfg = _parse_config(config)
        normalized: dict[str, object] = {
            "include_attachments": cfg.include_attachments,
            "include_spam_trash": cfg.include_spam_trash,
        }
        if cfg.label_ids:
            normalized["label_ids"] = list(cfg.label_ids)
        if cfg.exclude_label_ids:
            normalized["exclude_label_ids"] = list(cfg.exclude_label_ids)
        if cfg.query is not None:
            normalized["query"] = cfg.query
        if cfg.max_threads is not None:
            normalized["max_threads"] = cfg.max_threads
        return normalized

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Google Gmail read-only OAuth 2.0 spec + fixed pinned host set.

        Reads deployment-level client credentials directly off ``get_settings()``
        without binding the settings object (ADR-0019 §4).
        """
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
            token_url="https://oauth2.googleapis.com/token",
            scopes=("https://www.googleapis.com/auth/gmail.readonly",),
            client_id=get_settings().gmail_oauth_client_id,
            client_secret=get_settings().gmail_oauth_client_secret,
            allowed_hosts=(
                "accounts.google.com",
                "oauth2.googleapis.com",
                "gmail.googleapis.com",
            ),
            extra_authorize_params={"access_type": "offline", "prompt": "consent"},
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Provider-verified mailbox identity via ``users.getProfile``."""
        return await api.fetch_profile_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed mailbox ACL mapper (see ``acl.py``)."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Bounded token-validity probe via ``users.getProfile`` (never raises)."""
        try:
            email = await api.fetch_profile_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        if email is None:
            return ConnectorHealth(healthy=False, detail="missing_profile_email")
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of configured Gmail threads (ADR-0019 §3).

        Captures the mailbox's ``historyId`` via ``users.getProfile`` **before**
        enumerating threads so the first incremental replay covers any messages
        or label mutations arriving mid-enumeration.
        """
        from app.core.config import get_settings

        cap = get_settings().gmail_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = run.acl_context

        # 1. Capture verified mailbox identity and baseline historyId FIRST.
        profile = await api.get_profile(run.http)
        mailbox_email, baseline_history_id = _extract_profile_identity(profile)
        baseline_cursor = _encode_cursor(history_id=baseline_history_id, mailbox=mailbox_email)
        principals = (
            cls.map_acl(build_mailbox_owner_acl(mailbox_email), ctx)
            if ctx is not None
            else frozenset()
        )

        # 2. List matching threads.
        summaries = await api.list_threads(
            run.http,
            label_ids=cfg.label_ids,
            query=cfg.query,
            include_spam_trash=cfg.include_spam_trash,
            max_threads=cfg.max_threads,
        )

        # 3. Fetch full threads + bounded attachments.
        docs: list[FetchedDoc] = []
        skipped = 0
        seen_threads: set[str] = set()
        for summary in summaries:
            thread_id = summary.get("id")
            if not isinstance(thread_id, str) or not thread_id or thread_id in seen_threads:
                continue
            seen_threads.add(thread_id)
            thread = await api.get_thread(run.http, thread_id=thread_id)
            if thread is None:
                skipped += 1
                continue
            thread_docs, thread_skipped = await cls._build_thread_docs(
                run.http,
                thread,
                cfg=cfg,
                mailbox_email=mailbox_email,
                principals=principals,
                cap=cap,
            )
            docs.extend(thread_docs)
            skipped += thread_skipped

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
        """Incremental ``history.list`` replay yielding atomic :class:`SyncPage`\\ s.

        * Malformed cursor, mailbox switch, or HTTP 404/410 from ``history.list``
          raises :class:`CursorExpiredError` **before** yielding any page.
        * Deleted threads or threads filtered out by label changes emit into
          ``deleted_external_ids`` and ``stale_scope_ids``.
        * Label membership changes emit ``label:<id>`` into ``stale_scope_ids``
          and re-examine affected threads within ``_CASCADE_REFETCH_BUDGET``.
        * Unparseable history entries, per-thread fetch errors, or budget
          exhaustion emit ``PageIntegrity.INCOMPLETE`` so the framework fails
          closed source-wide (ADR-0019 §3).
        """
        from app.core.config import get_settings

        cap = get_settings().gmail_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = run.acl_context
        state = _decode_cursor(cursor)

        profile = await api.get_profile(run.http)
        mailbox_email, profile_history_id = _extract_profile_identity(profile)
        if state.mailbox is not None and state.mailbox != mailbox_email.casefold():
            raise CursorExpiredError("gmail cursor belongs to a different mailbox")

        principals = (
            cls.map_acl(build_mailbox_owner_acl(mailbox_email), ctx)
            if ctx is not None
            else frozenset()
        )
        mailbox_scope = f"mailbox:{mailbox_email.casefold()}"
        label_filter = cfg.label_ids[0] if len(cfg.label_ids) == 1 else None

        page_token = state.page_token
        refetch_budget = _CASCADE_REFETCH_BUDGET

        for _ in range(api._MAX_PAGINATION_PAGES):
            payload = await api.list_history_page(
                run.http,
                start_history_id=state.history_id,
                page_token=page_token,
                label_id=label_filter,
            )
            raw_history = payload.get("history")
            history_records = raw_history if isinstance(raw_history, list) else []

            raw_latest = payload.get("historyId")
            latest_str = str(raw_latest).strip() if raw_latest is not None else ""
            latest_history_id = (
                latest_str if _HISTORY_ID_RE.match(latest_str) else profile_history_id
            )
            next_token_raw = payload.get("nextPageToken")
            next_page_token = (
                next_token_raw if isinstance(next_token_raw, str) and next_token_raw else None
            )

            touched_threads, deletion_candidates, stale_scopes, incomplete = (
                cls._parse_history_records(history_records, cfg=cfg)
            )

            upserts: list[FetchedDoc] = []
            deleted: set[str] = set()

            for thread_id in touched_threads:
                if refetch_budget <= 0:
                    incomplete = True
                    stale_scopes.add(mailbox_scope)
                    break
                refetch_budget -= 1

                try:
                    thread = await api.get_thread(run.http, thread_id=thread_id)
                except ConnectorError:
                    incomplete = True
                    stale_scopes.add(f"thread:{thread_id}")
                    stale_scopes.add(mailbox_scope)
                    continue

                if thread is None:
                    deleted.add(f"thread:{thread_id}")
                    stale_scopes.add(f"thread:{thread_id}")
                    continue

                try:
                    thread_docs, _ = await cls._build_thread_docs(
                        run.http,
                        thread,
                        cfg=cfg,
                        mailbox_email=mailbox_email,
                        principals=principals,
                        cap=cap,
                    )
                except ConnectorError:
                    incomplete = True
                    stale_scopes.add(f"thread:{thread_id}")
                    stale_scopes.add(mailbox_scope)
                    continue

                if not thread_docs:
                    deleted.add(f"thread:{thread_id}")
                    stale_scopes.add(f"thread:{thread_id}")
                    continue

                if thread_id in deletion_candidates:
                    stale_scopes.add(f"thread:{thread_id}")
                upserts.extend(thread_docs)

            next_cursor = (
                _encode_cursor(
                    history_id=state.history_id,
                    mailbox=mailbox_email,
                    page_token=next_page_token,
                )
                if next_page_token is not None
                else _encode_cursor(history_id=latest_history_id, mailbox=mailbox_email)
            )

            yield SyncPage(
                upserts=tuple(upserts),
                deleted_external_ids=frozenset(deleted),
                next_cursor=next_cursor,
                stale_scope_ids=frozenset(stale_scopes),
                integrity=PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE,
            )

            if next_page_token is None:
                return
            page_token = next_page_token

        raise ConnectorError(
            "gmail history pagination exceeded safety limit",
            code="gmail_api_error",
        )

    # --- internals -----------------------------------------------------------

    @classmethod
    def _parse_history_records(
        cls,
        history_records: list[Any],
        *,
        cfg: _GmailConfig,
    ) -> tuple[list[str], set[str], set[str], bool]:
        """Extract touched threads, deletion candidates, stale scopes, and completeness."""
        touched_order: list[str] = []
        seen: set[str] = set()
        deletion_candidates: set[str] = set()
        stale_scopes: set[str] = set()
        incomplete = False
        excluded_labels = cfg.effective_excluded_labels

        def _touch(thread_id: str) -> None:
            if thread_id not in seen:
                seen.add(thread_id)
                touched_order.append(thread_id)

        for record in history_records:
            if not isinstance(record, Mapping):
                incomplete = True
                continue

            handled_any = False

            added = record.get("messagesAdded")
            if isinstance(added, list):
                handled_any = True
                for item in added:
                    tid = _history_item_thread_id(item)
                    if tid is None:
                        incomplete = True
                        continue
                    _touch(tid)

            removed = record.get("messagesDeleted")
            if isinstance(removed, list):
                handled_any = True
                for item in removed:
                    tid = _history_item_thread_id(item)
                    if tid is None:
                        incomplete = True
                        continue
                    _touch(tid)
                    deletion_candidates.add(tid)

            labels_added = record.get("labelsAdded")
            if isinstance(labels_added, list):
                handled_any = True
                for item in labels_added:
                    tid = _history_item_thread_id(item)
                    if tid is None:
                        incomplete = True
                        continue
                    _touch(tid)
                    item_labels = _history_item_labels(item)
                    for lbl in item_labels:
                        stale_scopes.add(f"label:{lbl}")
                    if item_labels & excluded_labels:
                        deletion_candidates.add(tid)
                        stale_scopes.add(f"thread:{tid}")

            labels_removed = record.get("labelsRemoved")
            if isinstance(labels_removed, list):
                handled_any = True
                for item in labels_removed:
                    tid = _history_item_thread_id(item)
                    if tid is None:
                        incomplete = True
                        continue
                    _touch(tid)
                    deletion_candidates.add(tid)
                    stale_scopes.add(f"thread:{tid}")
                    for lbl in _history_item_labels(item):
                        stale_scopes.add(f"label:{lbl}")

            if not handled_any:
                # An opaque history record with no actionable event lists
                # cannot be proven harmless — fail closed.
                incomplete = True

        return touched_order, deletion_candidates, stale_scopes, incomplete

    @classmethod
    async def _build_thread_docs(
        cls,
        http: httpx.AsyncClient,
        thread: Mapping[str, Any],
        *,
        cfg: _GmailConfig,
        mailbox_email: str,
        principals: frozenset[str],
        cap: int,
    ) -> tuple[list[FetchedDoc], int]:
        """Build the thread :class:`FetchedDoc` and bounded attachment docs."""
        thread_id = thread.get("id")
        if not isinstance(thread_id, str) or not thread_id:
            return [], 1

        raw_messages = thread.get("messages")
        if not isinstance(raw_messages, list) or not raw_messages:
            return [], 1

        excluded_labels = cfg.effective_excluded_labels
        eligible_messages: list[Mapping[str, Any]] = []
        thread_labels: set[str] = set()

        for msg in sorted(
            (m for m in raw_messages if isinstance(m, Mapping)),
            key=_message_sort_key,
        ):
            labels = _message_labels(msg)
            if labels & excluded_labels:
                continue
            eligible_messages.append(msg)
            thread_labels |= labels

        if not eligible_messages:
            return [], 0

        if cfg.label_ids and not set(cfg.label_ids).issubset(thread_labels):
            return [], 0

        subject: str | None = None
        latest_modified: datetime | None = None
        rendered_messages: list[str] = []
        attachment_descs: list[_AttachmentDescriptor] = []

        for msg in eligible_messages:
            msg_id = str(msg.get("id") or "")
            payload = msg.get("payload")
            payload_map = payload if isinstance(payload, Mapping) else {}
            headers = _extract_headers(payload_map)
            msg_subject = headers.get("subject")
            if subject is None and msg_subject:
                subject = msg_subject

            msg_dt = _message_modified_at(msg, headers)
            if msg_dt is not None and (latest_modified is None or msg_dt > latest_modified):
                latest_modified = msg_dt

            plain_chunks: list[str] = []
            html_chunks: list[str] = []
            _walk_mime_parts(
                payload_map,
                message_id=msg_id,
                modified_at=msg_dt,
                plain_chunks=plain_chunks,
                html_chunks=html_chunks,
                attachments=attachment_descs,
            )
            body_text = "\n\n".join(plain_chunks) if plain_chunks else "\n\n".join(html_chunks)
            if not body_text:
                snippet = msg.get("snippet")
                if isinstance(snippet, str) and snippet.strip():
                    body_text = _normalize_ws(snippet)

            header_lines: list[str] = []
            if headers.get("from"):
                header_lines.append(f"From: {headers['from']}")
            if headers.get("to"):
                header_lines.append(f"To: {headers['to']}")
            if headers.get("cc"):
                header_lines.append(f"Cc: {headers['cc']}")
            if headers.get("date"):
                header_lines.append(f"Date: {headers['date']}")
            if msg_subject and msg_subject != subject:
                header_lines.append(f"Subject: {msg_subject}")

            section = "\n".join(header_lines)
            if body_text:
                section = f"{section}\n\n{body_text}" if section else body_text
            if section:
                rendered_messages.append(section)

        final_subject = subject or "(No Subject)"
        thread_url = _thread_deep_link(thread_id)
        label_line = f"Labels: {', '.join(sorted(thread_labels))}" if thread_labels else ""
        preamble_lines = [f"Subject: {final_subject}"]
        if label_line:
            preamble_lines.append(label_line)
        full_text = "\n".join(preamble_lines)
        if rendered_messages:
            full_text = f"{full_text}\n\n" + "\n\n---\n\n".join(rendered_messages)

        scope_ids = frozenset(
            {
                f"mailbox:{mailbox_email.casefold()}",
                f"thread:{thread_id}",
                *(f"label:{lbl}" for lbl in sorted(thread_labels)),
            }
        )
        acl = SourceAcl(principals=principals, scope_ids=scope_ids)

        docs: list[FetchedDoc] = [
            FetchedDoc(
                title=final_subject,
                text=full_text,
                url=thread_url,
                external_id=f"thread:{thread_id}",
                modified_at=latest_modified,
                acl=acl,
                mime_type="text/plain",
            )
        ]
        skipped = 0

        if cfg.include_attachments and attachment_descs:
            att_docs, att_skipped = await cls._fetch_attachment_docs(
                http,
                attachment_descs,
                thread_id=thread_id,
                thread_subject=final_subject,
                thread_url=thread_url,
                acl=acl,
                cap=cap,
            )
            docs.extend(att_docs)
            skipped += att_skipped

        return docs, skipped

    @classmethod
    async def _fetch_attachment_docs(
        cls,
        http: httpx.AsyncClient,
        descriptors: list[_AttachmentDescriptor],
        *,
        thread_id: str,
        thread_subject: str,
        thread_url: str,
        acl: SourceAcl,
        cap: int,
    ) -> tuple[list[FetchedDoc], int]:
        """Download bounded, supported attachments inheriting the thread's exact ACL."""
        docs: list[FetchedDoc] = []
        skipped = 0
        for index, desc in enumerate(descriptors):
            if index >= _MAX_ATTACHMENTS_PER_THREAD:
                skipped += len(descriptors) - index
                break
            if desc.mime_type not in _PASSTHROUGH_MIMES:
                get_logger(__name__).info(
                    "gmail.skip_unsupported_attachment",
                    thread_id=thread_id,
                    attachment_id=desc.attachment_id,
                    mime=desc.mime_type,
                )
                skipped += 1
                continue
            if desc.declared_size is not None and desc.declared_size > cap:
                get_logger(__name__).info(
                    "gmail.skip_oversize_attachment",
                    thread_id=thread_id,
                    attachment_id=desc.attachment_id,
                    size=desc.declared_size,
                )
                skipped += 1
                continue
            payload = await api.get_attachment(
                http,
                message_id=desc.message_id,
                attachment_id=desc.attachment_id,
                max_bytes=cap,
            )
            if payload is None:
                get_logger(__name__).info(
                    "gmail.skip_oversize_or_missing_attachment",
                    thread_id=thread_id,
                    attachment_id=desc.attachment_id,
                )
                skipped += 1
                continue
            docs.append(
                FetchedDoc(
                    title=f"{thread_subject} — {desc.filename}",
                    text="",
                    url=thread_url,
                    external_id=f"attachment:{thread_id}:{desc.message_id}:{desc.attachment_id}",
                    modified_at=desc.modified_at,
                    acl=acl,
                    data=payload,
                    mime_type=desc.mime_type,
                )
            )
        return docs, skipped


def _history_item_thread_id(item: object) -> str | None:
    if not isinstance(item, Mapping):
        return None
    msg = item.get("message")
    if not isinstance(msg, Mapping):
        return None
    tid = msg.get("threadId")
    return tid if isinstance(tid, str) and tid else None


def _history_item_labels(item: object) -> frozenset[str]:
    if not isinstance(item, Mapping):
        return frozenset()
    raw = item.get("labelIds")
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(lbl for lbl in raw if isinstance(lbl, str) and lbl)


__all__ = ("GmailConnector", "extract_email_html")
