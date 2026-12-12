"""The Zendesk connector — read-only sync, ACL mirroring & cursor incremental export.

Issue #1153, ADR-0019 §2/§3/§5. The single module boundary that talks to
Zendesk (ADR-0004): plain httpx against Zendesk REST v2 cursor-based incremental
tickets export and Help Center (Guide) incremental articles API over the
framework's guarded, authenticated ``run.http`` — no vendor SDK, no vault/DB/
config-secret access from connector code (ADR-0019 §4 prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Zendesk OAuth 2.0 endpoints + strict pinned host set
  (``<configured_subdomain>.zendesk.com``, read-only scopes);
* ``fetch_account_email(http)`` — post-exchange identity probe
  (``GET /api/v2/users/me.json``);
* ``sync(source, run)`` — full read-only enumeration of Support tickets
  (with public + internal comments marked cleanly) and Help Center articles,
  capturing the baseline cursor before enumeration completes;
* ``fetch_changes(source, cursor, run)`` — incremental replay via Zendesk
  ``incremental/tickets/cursor.json`` + Help Center ``articles`` ``start_time``
  cursor + deleted-ticket reconciliation, yielding atomic :class:`SyncPage`
  batches with group/section cascade ``stale_scope_ids`` and fail-closed
  ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed Help Center public vs staff-only
  and ticket assignee/requester/group principal mapping
  (:mod:`app.connectors.zendesk.acl`).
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
from app.connectors.oauth import OAuthSpec
from app.connectors.zendesk import api
from app.connectors.zendesk.acl import map_acl as _map_acl_impl
from app.core.logging import get_logger
from app.domain.entities import Source

# Default pinned host when ZENDESK_OAUTH_SUBDOMAIN is not configured in local dev.
_DEFAULT_OAUTH_HOST = "zendesk.com"

# Locale format for optional Help Center locale allowlist (e.g. "en-us", "fr").
_LOCALE_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})*$")

# Whitespace normalization for extracted Help Center / comment HTML.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Tags whose contents are never readable prose in Help Center HTML.
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_HEADING_LEVELS = MappingProxyType({"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6})
_BLOCK_TAGS = frozenset({"p", "div", "br", "section", "article", "blockquote", "pre"})

# Statuses representing removed/deleted items in incremental feeds.
_DELETED_STATUSES = frozenset({"deleted", "archived", "trashed", "draft"})

# Bounded ACL lookup retries per user/segment (ADR-0019 §2 fail closed).
_ACL_FETCH_ATTEMPTS = 2

# Cascade re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Cursor schema version.
_CURSOR_VERSION = 1

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "subdomain",
        "brand_ids",
        "group_ids",
        "include_tickets",
        "include_help_center",
        "include_internal_comments",
        "help_center_locales",
        "collection_id",
    }
)


class _AclUnavailable(Exception):
    """A ticket/article's ACL dependency could not be fetched (fail closed)."""


@dataclass(frozen=True, slots=True)
class _ZendeskConfig:
    """Validated Zendesk source configuration."""

    subdomain: str
    brand_ids: tuple[int, ...]
    group_ids: tuple[int, ...]
    include_tickets: bool
    include_help_center: bool
    include_internal_comments: bool
    help_center_locales: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _CursorState:
    """Decoded composite incremental cursor for tickets, articles, and deletions."""

    subdomain: str
    tickets_cursor: str | None
    tickets_start_time: int
    articles_start_time: int
    deleted_tickets_since: str


def _encode_cursor(
    *,
    subdomain: str,
    tickets_cursor: str | None,
    tickets_start_time: int,
    articles_start_time: int,
    deleted_tickets_since: str,
) -> str:
    payload: dict[str, object] = {
        "v": _CURSOR_VERSION,
        "subdomain": subdomain,
        "tickets_start_time": tickets_start_time,
        "articles_start_time": articles_start_time,
        "deleted_tickets_since": deleted_tickets_since,
    }
    if tickets_cursor is not None:
        payload["tickets_cursor"] = tickets_cursor
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


@dataclass(slots=True)
class _RunCache:
    """Per-run memo of resolved Zendesk users and Help Center user segments."""

    users: dict[int, dict[str, Any] | None] = field(default_factory=dict)
    user_segments: dict[int, dict[str, Any] | None] = field(default_factory=dict)

    def ingest_users(self, raw_users: object) -> None:
        if not isinstance(raw_users, list):
            return
        for entry in raw_users:
            if not isinstance(entry, dict):
                continue
            uid = entry.get("id")
            if isinstance(uid, int) and not isinstance(uid, bool):
                self.users[uid] = entry


class _HtmlTextExtractor(HTMLParser):
    """Extract clean structured plain text from Zendesk Help Center/comment HTML."""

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

    def text(self) -> str:
        return "".join(self._parts)


def _normalize_ws(text: str) -> str:
    collapsed = _WS_RUN.sub(" ", text)
    collapsed = _BLANK_LINES.sub("\n\n", collapsed)
    return "\n".join(line.strip() for line in collapsed.splitlines()).strip()


def extract_html_text(html: str) -> str:
    """Convert Zendesk HTML (Help Center body / HTML comments) to clean plain text."""
    if not html:
        return ""
    parser = _HtmlTextExtractor()
    parser.feed(html)
    parser.close()
    return _normalize_ws(parser.text())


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


def _as_positive_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _parse_positive_int_list(raw: object, *, field_name: str) -> tuple[int, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConnectorConfigError(f"{field_name} must be a list of positive integers")
    seen: set[int] = set()
    out: list[int] = []
    for item in raw:
        parsed = _as_positive_int(item)
        if parsed is None:
            raise ConnectorConfigError(f"each {field_name} entry must be a positive integer")
        if parsed not in seen:
            seen.add(parsed)
            out.append(parsed)
    return tuple(out)


def _parse_locale_list(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConnectorConfigError("help_center_locales must be a list of locale tags")
    seen: set[str] = set()
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ConnectorConfigError("each help_center_locales entry must be a string")
        locale = item.strip().casefold()
        if not _LOCALE_RE.match(locale):
            raise ConnectorConfigError(f"invalid help_center_locales entry {item!r}")
        if locale not in seen:
            seen.add(locale)
            out.append(locale)
    return tuple(out)


def _configured_oauth_subdomain() -> str:
    """Read and validate the optional deployment-level Zendesk OAuth subdomain."""
    from app.core.config import get_settings

    raw = get_settings().zendesk_oauth_subdomain
    cleaned = raw.strip().casefold()
    if cleaned and not api.SUBDOMAIN_RE.match(cleaned):
        raise ConnectorConfigError(
            "configured ZENDESK_OAUTH_SUBDOMAIN is not a valid Zendesk subdomain label",
            code="invalid_config",
        )
    return cleaned


def _configured_oauth_host() -> str:
    """Return the pinned OAuth/API host for this deployment."""
    subdomain = _configured_oauth_subdomain()
    return f"{subdomain}.zendesk.com" if subdomain else _DEFAULT_OAUTH_HOST


def _parse_config(config: Mapping[str, object]) -> _ZendeskConfig:
    """Validate and normalize Zendesk connector config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown zendesk config keys: {', '.join(unknown)}")

    raw_subdomain = config.get("subdomain")
    if not isinstance(raw_subdomain, str) or not raw_subdomain.strip():
        raise ConnectorConfigError("subdomain must be a non-empty Zendesk subdomain label")
    subdomain = raw_subdomain.strip().casefold()
    if not api.SUBDOMAIN_RE.match(subdomain):
        raise ConnectorConfigError(
            "subdomain must be a valid lowercase Zendesk subdomain label (no dots or scheme)"
        )

    configured = _configured_oauth_subdomain()
    if configured and subdomain != configured:
        raise ConnectorConfigError(
            f"subdomain {subdomain!r} does not match pinned Zendesk OAuth subdomain {configured!r}",
            code="subdomain_mismatch",
        )

    brand_ids = _parse_positive_int_list(config.get("brand_ids"), field_name="brand_ids")
    group_ids = _parse_positive_int_list(config.get("group_ids"), field_name="group_ids")
    locales = _parse_locale_list(config.get("help_center_locales"))

    include_tickets = config.get("include_tickets", True)
    if not isinstance(include_tickets, bool):
        raise ConnectorConfigError("include_tickets must be a boolean")

    include_help_center = config.get("include_help_center", True)
    if not isinstance(include_help_center, bool):
        raise ConnectorConfigError("include_help_center must be a boolean")

    include_internal_comments = config.get("include_internal_comments", True)
    if not isinstance(include_internal_comments, bool):
        raise ConnectorConfigError("include_internal_comments must be a boolean")

    if not include_tickets and not include_help_center:
        raise ConnectorConfigError(
            "at least one of include_tickets or include_help_center must be true"
        )

    return _ZendeskConfig(
        subdomain=subdomain,
        brand_ids=brand_ids,
        group_ids=group_ids,
        include_tickets=include_tickets,
        include_help_center=include_help_center,
        include_internal_comments=include_internal_comments,
        help_center_locales=locales,
    )


def _decode_cursor(cursor: str, *, expected_subdomain: str) -> _CursorState:
    """Decode and validate a Zendesk incremental cursor; raises CursorExpiredError."""
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("zendesk cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("zendesk cursor version mismatch")
    if parsed.get("subdomain") != expected_subdomain:
        raise CursorExpiredError("zendesk cursor subdomain mismatch")

    tickets_cursor_raw = parsed.get("tickets_cursor")
    if tickets_cursor_raw is not None and (
        not isinstance(tickets_cursor_raw, str) or not tickets_cursor_raw
    ):
        raise CursorExpiredError("zendesk cursor has invalid tickets_cursor")

    tickets_start_raw = parsed.get("tickets_start_time", 0)
    if (
        not isinstance(tickets_start_raw, int)
        or isinstance(tickets_start_raw, bool)
        or tickets_start_raw < 0
    ):
        raise CursorExpiredError("zendesk cursor has invalid tickets_start_time")

    articles_start_raw = parsed.get("articles_start_time")
    if (
        not isinstance(articles_start_raw, int)
        or isinstance(articles_start_raw, bool)
        or articles_start_raw < 0
    ):
        raise CursorExpiredError("zendesk cursor missing valid articles_start_time")

    deleted_since = parsed.get("deleted_tickets_since")
    if not isinstance(deleted_since, str) or _parse_iso_utc(deleted_since) is None:
        raise CursorExpiredError("zendesk cursor missing valid deleted_tickets_since")

    return _CursorState(
        subdomain=expected_subdomain,
        tickets_cursor=tickets_cursor_raw,
        tickets_start_time=tickets_start_raw,
        articles_start_time=articles_start_raw,
        deleted_tickets_since=deleted_since,
    )


def _ticket_deep_link(subdomain: str, ticket_id: int) -> str:
    return f"https://{api.zendesk_host(subdomain)}/agent/tickets/{ticket_id}"


def _article_deep_link(article: Mapping[str, Any], *, subdomain: str, article_id: int) -> str:
    """Construct a safe clickable Zendesk Help Center article deep link."""
    expected_host = api.zendesk_host(subdomain)
    raw_url = article.get("html_url")
    if isinstance(raw_url, str) and raw_url.startswith("https://"):
        parsed = urlsplit(raw_url)
        if (
            parsed.scheme == "https"
            and "@" not in parsed.netloc
            and (parsed.hostname or "").casefold() == expected_host
        ):
            return raw_url
    raw_locale = article.get("locale")
    locale = (
        raw_locale.strip().casefold()
        if isinstance(raw_locale, str) and _LOCALE_RE.match(raw_locale.strip().casefold())
        else "en-us"
    )
    return f"https://{expected_host}/hc/{quote(locale, safe='')}/articles/{article_id}"


def _ticket_in_scope(ticket: Mapping[str, Any], cfg: _ZendeskConfig) -> bool:
    if cfg.brand_ids:
        brand_id = _as_positive_int(ticket.get("brand_id"))
        if brand_id not in cfg.brand_ids:
            return False
    if cfg.group_ids:
        group_id = _as_positive_int(ticket.get("group_id"))
        if group_id not in cfg.group_ids:
            return False
    return True


def _article_in_scope(article: Mapping[str, Any], cfg: _ZendeskConfig) -> bool:
    if cfg.help_center_locales:
        raw_locale = article.get("locale")
        locale = raw_locale.strip().casefold() if isinstance(raw_locale, str) else ""
        if locale not in cfg.help_center_locales:
            return False
    if cfg.brand_ids:
        brand_id = _as_positive_int(article.get("brand_id"))
        if brand_id is not None and brand_id not in cfg.brand_ids:
            return False
    return True


def _user_entry(
    user: Mapping[str, Any],
    *,
    role: str,
    inherited: bool,
) -> dict[str, object] | None:
    email = user.get("email")
    if not isinstance(email, str) or not email:
        return None
    entry: dict[str, object] = {
        "type": "user",
        "role": role,
        "email": email,
        "inherited": inherited,
    }
    if user.get("suspended") is True:
        entry["suspended"] = True
    if user.get("active") is False:
        entry["active"] = False
    if user.get("deleted") is True:
        entry["deleted"] = True
    return entry


def _extract_id_list(value: object) -> list[int]:
    if not isinstance(value, list):
        return []
    out: list[int] = []
    for item in value:
        parsed = _as_positive_int(item)
        if parsed is not None:
            out.append(parsed)
    return out


def _effective_acl_context(ctx: AclMappingContext | None) -> AclMappingContext:
    if ctx is not None:
        return ctx
    return AclMappingContext(
        email_to_user_id=MappingProxyType({}),
        evaluated_at=datetime.fromtimestamp(0, tz=UTC),
    )


def _format_comment(
    comment: Mapping[str, Any],
    *,
    cache: _RunCache,
) -> tuple[str, bool] | None:
    """Format one Zendesk ticket comment as ``(formatted_block, is_internal)``."""
    is_public = comment.get("public")
    if not isinstance(is_public, bool):
        # Unknown visibility on a comment defaults to treating it as internal
        # so an unlabelled private note can never be treated as public.
        is_public = False
    is_internal = not is_public

    plain = comment.get("plain_body") or comment.get("body")
    if isinstance(plain, str) and plain.strip():
        body = _normalize_ws(plain)
    else:
        html_body = comment.get("html_body")
        body = extract_html_text(html_body) if isinstance(html_body, str) else ""
    if not body:
        return None

    marker = "[Internal Note]" if is_internal else "[Public Comment]"
    author_label = ""
    author_id = _as_positive_int(comment.get("author_id"))
    if author_id is not None:
        user = cache.users.get(author_id)
        if isinstance(user, Mapping):
            name = user.get("name") or user.get("email")
            if isinstance(name, str) and name.strip():
                author_label = f" by {name.strip()}"
    created_at = comment.get("created_at")
    ts_label = f" ({created_at})" if isinstance(created_at, str) and created_at else ""
    return f"{marker}{author_label}{ts_label}:\n{body}", is_internal


@dataclass(frozen=True, eq=False, repr=False)
class ZendeskConnector:
    """Managed read-only Zendesk connector (ADR-0019, Issue #1153)."""

    name = "zendesk"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalize Zendesk source config (INV-8)."""
        parsed = _parse_config(config)
        out: dict[str, object] = {
            "subdomain": parsed.subdomain,
            "include_tickets": parsed.include_tickets,
            "include_help_center": parsed.include_help_center,
            "include_internal_comments": parsed.include_internal_comments,
        }
        if parsed.brand_ids:
            out["brand_ids"] = list(parsed.brand_ids)
        if parsed.group_ids:
            out["group_ids"] = list(parsed.group_ids)
        if parsed.help_center_locales:
            out["help_center_locales"] = list(parsed.help_center_locales)
        return out

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Zendesk OAuth 2.0 endpoints + strict pinned host set (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        host = _configured_oauth_host()
        client_id = get_settings().zendesk_oauth_client_id
        client_secret = get_settings().zendesk_oauth_client_secret

        return OAuthSpec(
            authorize_url=f"https://{host}/oauth/authorizations/new",
            token_url=f"https://{host}/oauth/tokens",
            scopes=(
                "tickets:read",
                "hc:read",
                "users:read",
                "groups:read",
            ),
            client_id=client_id,
            client_secret=client_secret,
            allowed_hosts=(host,),
            extra_authorize_params={},
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange Zendesk identity probe (``GET /api/v2/users/me.json``)."""
        host = _configured_oauth_host()
        return await api.fetch_me_email(http, host=host)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed Help Center + Support ticket ACL mapping."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe (``GET /api/v2/users/me.json``); never raises."""
        try:
            cfg = _parse_config(source.config)
            email = await api.fetch_me_email(run.http, host=api.zendesk_host(cfg.subdomain))
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of Support tickets and Help Center articles."""
        cfg = _parse_config(source.config)
        ctx = run.acl_context
        cache = _RunCache()

        # Capture pre-enumeration timestamps so the first incremental replay
        # covers any mutations occurring during the full enumeration window.
        now_utc = datetime.now(UTC)
        baseline_epoch = int(now_utc.timestamp())
        baseline_deleted_since = _format_iso_utc(now_utc)
        baseline_tickets_cursor: str | None = None

        docs: list[FetchedDoc] = []
        skipped = 0

        if cfg.include_tickets:
            cursor_token: str | None = None
            seen_cursors: set[str] = set()
            for _ in range(api._MAX_PAGINATION_PAGES):
                payload = await api.incremental_tickets_cursor_page(
                    run.http,
                    subdomain=cfg.subdomain,
                    cursor=cursor_token,
                    start_time=0 if cursor_token is None else None,
                )
                cache.ingest_users(payload.get("users"))
                raw_tickets = payload.get("tickets")
                tickets = raw_tickets if isinstance(raw_tickets, list) else []
                for ticket in tickets:
                    if not isinstance(ticket, dict):
                        skipped += 1
                        continue
                    status = ticket.get("status")
                    if ticket.get("removed") is True or (
                        isinstance(status, str) and status.casefold() in _DELETED_STATUSES
                    ):
                        continue
                    if not _ticket_in_scope(ticket, cfg):
                        continue
                    try:
                        doc = await cls._build_ticket_doc(
                            run.http, ticket, cfg=cfg, ctx=ctx, cache=cache
                        )
                    except _AclUnavailable:
                        skipped += 1
                        continue
                    if doc is not None:
                        docs.append(doc)
                    else:
                        skipped += 1

                after_cursor = payload.get("after_cursor")
                if isinstance(after_cursor, str) and after_cursor:
                    baseline_tickets_cursor = after_cursor
                if (
                    payload.get("end_of_stream") is True
                    or not isinstance(after_cursor, str)
                    or not after_cursor
                    or after_cursor in seen_cursors
                ):
                    break
                seen_cursors.add(after_cursor)
                cursor_token = after_cursor
            else:
                raise ConnectorError(
                    "zendesk tickets pagination exceeded safety limit",
                    code="zendesk_api_error",
                )

        articles_cursor_time = baseline_epoch
        if cfg.include_help_center:
            start_time = 0
            for _ in range(api._MAX_PAGINATION_PAGES):
                payload = await api.incremental_articles_page(
                    run.http, subdomain=cfg.subdomain, start_time=start_time
                )
                raw_articles = payload.get("articles")
                articles = raw_articles if isinstance(raw_articles, list) else []
                for article in articles:
                    if not isinstance(article, dict):
                        skipped += 1
                        continue
                    if cls._is_article_removed(article):
                        continue
                    if not _article_in_scope(article, cfg):
                        continue
                    try:
                        doc = await cls._build_article_doc(
                            run.http, article, cfg=cfg, ctx=ctx, cache=cache
                        )
                    except _AclUnavailable:
                        skipped += 1
                        continue
                    if doc is not None:
                        docs.append(doc)
                    else:
                        skipped += 1

                end_time = payload.get("end_time")
                if payload.get("end_of_stream") is True:
                    if isinstance(end_time, int) and not isinstance(end_time, bool):
                        articles_cursor_time = min(articles_cursor_time, end_time)
                    break
                if (
                    not isinstance(end_time, int)
                    or isinstance(end_time, bool)
                    or end_time <= start_time
                ):
                    break
                start_time = end_time
            else:
                raise ConnectorError(
                    "zendesk articles pagination exceeded safety limit",
                    code="zendesk_api_error",
                )

        baseline_cursor = _encode_cursor(
            subdomain=cfg.subdomain,
            tickets_cursor=baseline_tickets_cursor,
            tickets_start_time=baseline_epoch,
            articles_start_time=articles_cursor_time,
            deleted_tickets_since=baseline_deleted_since,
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
        """Incremental Zendesk tickets cursor + Help Center articles replay.

        Yields one :class:`SyncPage` per provider page for atomic framework
        commits. Handles:

        * deleted tickets (both ``status="deleted"`` in the cursor export and
          ``GET /api/v2/deleted_tickets.json`` reconciliation) + draft/deleted
          Help Center articles → ``deleted_external_ids``;
        * group/section/segment ACL container changes → ``stale_scope_ids`` +
          budget-bounded re-examination;
        * missing metadata, enumeration failure, budget exhaustion, or
          unreadable ACL dependencies → ``PageIntegrity.INCOMPLETE``;
        * malformed/mismatched/HTTP-410 cursor → :class:`CursorExpiredError`
          before any page is yielded.
        """
        cfg = _parse_config(source.config)
        state = _decode_cursor(cursor, expected_subdomain=cfg.subdomain)
        tickets_cursor = state.tickets_cursor
        tickets_start_time = state.tickets_start_time
        articles_start_time = state.articles_start_time
        deleted_tickets_since = state.deleted_tickets_since
        ctx = run.acl_context
        cache = _RunCache()
        refetch_budget = _CASCADE_REFETCH_BUDGET
        yielded_any = False

        if cfg.include_tickets:
            seen_cursors: set[str] = set()
            for _ in range(api._MAX_PAGINATION_PAGES):
                payload = await api.incremental_tickets_cursor_page(
                    run.http,
                    subdomain=cfg.subdomain,
                    cursor=tickets_cursor,
                    start_time=tickets_start_time if tickets_cursor is None else None,
                )
                cache.ingest_users(payload.get("users"))

                upserts: list[FetchedDoc] = []
                upserted_ids: set[str] = set()
                deleted: set[str] = set()
                stale_scopes: set[str] = set()
                incomplete = False

                raw_tickets = payload.get("tickets")
                tickets = raw_tickets if isinstance(raw_tickets, list) else []
                for item in tickets:
                    if not isinstance(item, dict):
                        incomplete = True
                        continue
                    item_type = item.get("type")
                    if item_type == "group":
                        gid = _as_positive_int(item.get("id"))
                        if gid is None:
                            incomplete = True
                            continue
                        stale_scopes.add(f"group:{gid}")
                        docs_g, used, complete = await cls._refetch_group_tickets(
                            run.http,
                            group_id=gid,
                            cfg=cfg,
                            ctx=ctx,
                            cache=cache,
                            already_emitted=upserted_ids,
                            budget=refetch_budget,
                        )
                        refetch_budget -= used
                        upserts.extend(docs_g)
                        if not complete:
                            incomplete = True
                        continue

                    ticket_id = _as_positive_int(item.get("id"))
                    if ticket_id is None:
                        incomplete = True
                        continue

                    status = item.get("status")
                    if item.get("removed") is True or (
                        isinstance(status, str) and status.casefold() in _DELETED_STATUSES
                    ):
                        deleted.add(f"ticket:{ticket_id}")
                        continue

                    if (
                        item.get("subject") is None
                        and item.get("description") is None
                        and status is None
                    ):
                        incomplete = True
                        continue

                    if not _ticket_in_scope(item, cfg):
                        deleted.add(f"ticket:{ticket_id}")
                        continue

                    try:
                        doc = await cls._build_ticket_doc(
                            run.http, item, cfg=cfg, ctx=ctx, cache=cache
                        )
                    except _AclUnavailable:
                        incomplete = True
                        continue
                    if doc is None:
                        incomplete = True
                        continue
                    if doc.external_id is not None:
                        upserted_ids.add(doc.external_id)
                    upserts.append(doc)

                # Explicit container cascade list (e.g. group ACL membership/role updates).
                for gid in _extract_id_list(payload.get("changed_group_ids")):
                    stale_scopes.add(f"group:{gid}")
                    docs_g, used, complete = await cls._refetch_group_tickets(
                        run.http,
                        group_id=gid,
                        cfg=cfg,
                        ctx=ctx,
                        cache=cache,
                        already_emitted=upserted_ids,
                        budget=refetch_budget,
                    )
                    refetch_budget -= used
                    upserts.extend(docs_g)
                    if not complete:
                        incomplete = True

                for bid in _extract_id_list(payload.get("changed_brand_ids")):
                    stale_scopes.add(f"brand:{bid}")

                end_of_stream = payload.get("end_of_stream") is True
                if end_of_stream:
                    reconciled_deleted, reconcile_ok = await cls._reconcile_deleted_tickets(
                        run.http,
                        subdomain=cfg.subdomain,
                        since_iso=deleted_tickets_since,
                    )
                    deleted.update(reconciled_deleted)
                    if not reconcile_ok:
                        incomplete = True
                    else:
                        deleted_tickets_since = _format_iso_utc(datetime.now(UTC))

                after_cursor = payload.get("after_cursor")
                if isinstance(after_cursor, str) and after_cursor:
                    tickets_cursor = after_cursor

                yield SyncPage(
                    upserts=tuple(upserts),
                    deleted_external_ids=frozenset(deleted),
                    next_cursor=_encode_cursor(
                        subdomain=cfg.subdomain,
                        tickets_cursor=tickets_cursor,
                        tickets_start_time=tickets_start_time,
                        articles_start_time=articles_start_time,
                        deleted_tickets_since=deleted_tickets_since,
                    ),
                    stale_scope_ids=frozenset(stale_scopes),
                    integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
                )
                yielded_any = True

                if (
                    end_of_stream
                    or not isinstance(after_cursor, str)
                    or not after_cursor
                    or after_cursor in seen_cursors
                ):
                    break
                seen_cursors.add(after_cursor)
            else:
                raise ConnectorError(
                    "zendesk tickets incremental pagination exceeded safety limit",
                    code="zendesk_api_error",
                )

        if cfg.include_help_center:
            for _ in range(api._MAX_PAGINATION_PAGES):
                payload = await api.incremental_articles_page(
                    run.http, subdomain=cfg.subdomain, start_time=articles_start_time
                )
                upserts = []
                upserted_ids = set()
                deleted = set()
                stale_scopes = set()
                incomplete = False

                raw_articles = payload.get("articles")
                articles = raw_articles if isinstance(raw_articles, list) else []
                for item in articles:
                    if not isinstance(item, dict):
                        incomplete = True
                        continue
                    item_type = item.get("type")
                    if item_type == "section":
                        sid = _as_positive_int(item.get("id"))
                        if sid is None:
                            incomplete = True
                            continue
                        stale_scopes.add(f"section:{sid}")
                        docs_s, used, complete = await cls._refetch_section_articles(
                            run.http,
                            section_id=sid,
                            cfg=cfg,
                            ctx=ctx,
                            cache=cache,
                            already_emitted=upserted_ids,
                            budget=refetch_budget,
                        )
                        refetch_budget -= used
                        upserts.extend(docs_s)
                        if not complete:
                            incomplete = True
                        continue

                    article_id = _as_positive_int(item.get("id"))
                    if article_id is None:
                        incomplete = True
                        continue

                    if cls._is_article_removed(item):
                        deleted.add(f"article:{article_id}")
                        continue

                    if (
                        item.get("title") is None
                        and item.get("body") is None
                        and item.get("section_id") is None
                    ):
                        incomplete = True
                        continue

                    if not _article_in_scope(item, cfg):
                        deleted.add(f"article:{article_id}")
                        continue

                    try:
                        doc = await cls._build_article_doc(
                            run.http, item, cfg=cfg, ctx=ctx, cache=cache
                        )
                    except _AclUnavailable:
                        incomplete = True
                        continue
                    if doc is None:
                        incomplete = True
                        continue
                    if doc.external_id is not None:
                        upserted_ids.add(doc.external_id)
                    upserts.append(doc)

                for sid in _extract_id_list(payload.get("changed_section_ids")):
                    stale_scopes.add(f"section:{sid}")
                    docs_s, used, complete = await cls._refetch_section_articles(
                        run.http,
                        section_id=sid,
                        cfg=cfg,
                        ctx=ctx,
                        cache=cache,
                        already_emitted=upserted_ids,
                        budget=refetch_budget,
                    )
                    refetch_budget -= used
                    upserts.extend(docs_s)
                    if not complete:
                        incomplete = True

                for seg_id in _extract_id_list(payload.get("changed_user_segment_ids")):
                    stale_scopes.add(f"segment:{seg_id}")

                end_time = payload.get("end_time")
                prev_start = articles_start_time
                if (
                    isinstance(end_time, int)
                    and not isinstance(end_time, bool)
                    and end_time > articles_start_time
                ):
                    articles_start_time = end_time

                yield SyncPage(
                    upserts=tuple(upserts),
                    deleted_external_ids=frozenset(deleted),
                    next_cursor=_encode_cursor(
                        subdomain=cfg.subdomain,
                        tickets_cursor=tickets_cursor,
                        tickets_start_time=tickets_start_time,
                        articles_start_time=articles_start_time,
                        deleted_tickets_since=deleted_tickets_since,
                    ),
                    stale_scope_ids=frozenset(stale_scopes),
                    integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
                )
                yielded_any = True

                if payload.get("end_of_stream") is True or articles_start_time <= prev_start:
                    break
            else:
                raise ConnectorError(
                    "zendesk articles incremental pagination exceeded safety limit",
                    code="zendesk_api_error",
                )

        if not yielded_any:
            yield SyncPage(
                upserts=(),
                deleted_external_ids=frozenset(),
                next_cursor=_encode_cursor(
                    subdomain=cfg.subdomain,
                    tickets_cursor=tickets_cursor,
                    tickets_start_time=tickets_start_time,
                    articles_start_time=articles_start_time,
                    deleted_tickets_since=deleted_tickets_since,
                ),
            )

    # --- helpers -------------------------------------------------------------

    @staticmethod
    def _is_article_removed(article: Mapping[str, Any]) -> bool:
        if article.get("removed") is True or article.get("deleted") is True:
            return True
        if article.get("draft") is True:
            return True
        status = article.get("status")
        return isinstance(status, str) and status.casefold() in _DELETED_STATUSES

    @classmethod
    async def _resolve_user(
        cls,
        http: httpx.AsyncClient,
        *,
        subdomain: str,
        user_id: int,
        cache: _RunCache,
    ) -> dict[str, Any] | None:
        if user_id in cache.users:
            return cache.users[user_id]
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                user = await api.get_user(http, subdomain=subdomain, user_id=user_id)
                cache.users[user_id] = user
                return user
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "zendesk.user_fetch_failed",
                        user_id=user_id,
                        code=exc.code,
                    )
                    cache.users[user_id] = None
                    return None
        return None  # pragma: no cover

    @classmethod
    async def _resolve_user_segment(
        cls,
        http: httpx.AsyncClient,
        *,
        subdomain: str,
        user_segment_id: int,
        cache: _RunCache,
    ) -> dict[str, Any] | None:
        if user_segment_id in cache.user_segments:
            return cache.user_segments[user_segment_id]
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                segment = await api.get_user_segment(
                    http, subdomain=subdomain, user_segment_id=user_segment_id
                )
                cache.user_segments[user_segment_id] = segment
                return segment
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "zendesk.user_segment_fetch_failed",
                        user_segment_id=user_segment_id,
                        code=exc.code,
                    )
                    cache.user_segments[user_segment_id] = None
                    return None
        return None  # pragma: no cover

    @classmethod
    async def _reconcile_deleted_tickets(
        cls,
        http: httpx.AsyncClient,
        *,
        subdomain: str,
        since_iso: str,
    ) -> tuple[set[str], bool]:
        """Fetch soft-deleted tickets and return external IDs deleted since ``since_iso``."""
        since_dt = _parse_iso_utc(since_iso)
        try:
            deleted_rows = await api.list_deleted_tickets(http, subdomain=subdomain)
        except ConnectorError as exc:
            get_logger(__name__).warning(
                "zendesk.deleted_tickets_reconcile_failed",
                code=exc.code,
            )
            return set(), False

        external_ids: set[str] = set()
        for row in deleted_rows:
            tid = _as_positive_int(row.get("id"))
            if tid is None:
                continue
            deleted_at = _parse_iso_utc(row.get("deleted_at"))
            if since_dt is None or deleted_at is None or deleted_at >= since_dt:
                external_ids.add(f"ticket:{tid}")
        return external_ids, True

    @classmethod
    async def _build_ticket_doc(
        cls,
        http: httpx.AsyncClient,
        ticket: Mapping[str, Any],
        *,
        cfg: _ZendeskConfig,
        ctx: AclMappingContext | None,
        cache: _RunCache,
    ) -> FetchedDoc | None:
        ticket_id = _as_positive_int(ticket.get("id"))
        if ticket_id is None:
            return None

        comments, comment_users = await api.list_ticket_comments(
            http, subdomain=cfg.subdomain, ticket_id=ticket_id
        )
        cache.ingest_users(comment_users)

        formatted_comments: list[str] = []
        included_internal = False
        for comment in comments:
            rendered = _format_comment(comment, cache=cache)
            if rendered is None:
                continue
            block, is_internal = rendered
            if is_internal and not cfg.include_internal_comments:
                continue
            if is_internal:
                included_internal = True
            formatted_comments.append(block)

        raw_is_public = ticket.get("is_public")
        # Missing is_public fails closed as private (agent-only).
        is_public = raw_is_public if isinstance(raw_is_public, bool) else False

        permissions: list[dict[str, object]] = []

        assignee_id = _as_positive_int(ticket.get("assignee_id"))
        if assignee_id is not None:
            assignee = await cls._resolve_user(
                http, subdomain=cfg.subdomain, user_id=assignee_id, cache=cache
            )
            if assignee is None:
                raise _AclUnavailable(f"ticket:{ticket_id}:assignee:{assignee_id}")
            entry = _user_entry(assignee, role="assignee", inherited=False)
            if entry is not None:
                permissions.append(entry)

        requester_id = _as_positive_int(ticket.get("requester_id"))
        if requester_id is not None:
            requester = await cls._resolve_user(
                http, subdomain=cfg.subdomain, user_id=requester_id, cache=cache
            )
            if requester is None:
                raise _AclUnavailable(f"ticket:{ticket_id}:requester:{requester_id}")
            entry = _user_entry(requester, role="requester", inherited=True)
            if entry is not None:
                permissions.append(entry)

        for follower_id in _extract_id_list(ticket.get("follower_ids")):
            follower = await cls._resolve_user(
                http, subdomain=cfg.subdomain, user_id=follower_id, cache=cache
            )
            if follower is None:
                raise _AclUnavailable(f"ticket:{ticket_id}:follower:{follower_id}")
            entry = _user_entry(follower, role="follower", inherited=False)
            if entry is not None:
                permissions.append(entry)

        for collab_id in _extract_id_list(ticket.get("collaborator_ids")):
            collab = await cls._resolve_user(
                http, subdomain=cfg.subdomain, user_id=collab_id, cache=cache
            )
            if collab is None:
                raise _AclUnavailable(f"ticket:{ticket_id}:collaborator:{collab_id}")
            entry = _user_entry(collab, role="collaborator", inherited=True)
            if entry is not None:
                permissions.append(entry)

        group_id = _as_positive_int(ticket.get("group_id"))
        if group_id is not None:
            permissions.append({"type": "group", "role": "agent", "group_id": group_id})

        raw_acl: dict[str, object] = {
            "resource_type": "ticket",
            "is_public": is_public,
            "has_internal_comments": included_internal,
            "permissions": permissions,
        }
        principals = cls.map_acl(raw_acl, _effective_acl_context(ctx))

        scopes: set[str] = set()
        if group_id is not None:
            scopes.add(f"group:{group_id}")
        brand_id = _as_positive_int(ticket.get("brand_id"))
        if brand_id is not None:
            scopes.add(f"brand:{brand_id}")
        org_id = _as_positive_int(ticket.get("organization_id"))
        if org_id is not None:
            scopes.add(f"org:{org_id}")

        raw_subject = ticket.get("subject")
        subject = (
            raw_subject.strip()
            if isinstance(raw_subject, str) and raw_subject.strip()
            else f"Ticket #{ticket_id}"
        )
        title = f"Ticket #{ticket_id}: {subject}"

        meta_parts = [f"Ticket #{ticket_id}"]
        status = ticket.get("status")
        if isinstance(status, str) and status:
            meta_parts.append(f"Status: {status}")
        priority = ticket.get("priority")
        if isinstance(priority, str) and priority:
            meta_parts.append(f"Priority: {priority}")
        if group_id is not None:
            meta_parts.append(f"Group: {group_id}")
        if brand_id is not None:
            meta_parts.append(f"Brand: {brand_id}")
        raw_tags = ticket.get("tags")
        if isinstance(raw_tags, list):
            tag_strs = [str(t).strip() for t in raw_tags if isinstance(t, str) and t.strip()]
            if tag_strs:
                meta_parts.append(f"Tags: {', '.join(tag_strs)}")

        sections = [" | ".join(meta_parts), f"# {subject}"]
        description = ticket.get("description")
        if isinstance(description, str) and description.strip():
            sections.append(_normalize_ws(description))
        if formatted_comments:
            sections.append("## Comments\n\n" + "\n\n".join(formatted_comments))

        return FetchedDoc(
            title=title,
            text="\n\n".join(sections),
            url=_ticket_deep_link(cfg.subdomain, ticket_id),
            external_id=f"ticket:{ticket_id}",
            modified_at=_parse_iso_utc(ticket.get("updated_at") or ticket.get("created_at")),
            acl=SourceAcl(principals=principals, scope_ids=frozenset(scopes)),
            mime_type="text/plain",
        )

    @classmethod
    async def _build_article_doc(
        cls,
        http: httpx.AsyncClient,
        article: Mapping[str, Any],
        *,
        cfg: _ZendeskConfig,
        ctx: AclMappingContext | None,
        cache: _RunCache,
    ) -> FetchedDoc | None:
        article_id = _as_positive_int(article.get("id"))
        if article_id is None:
            return None

        user_segment_id = _as_positive_int(article.get("user_segment_id"))
        segment: dict[str, Any] | None = None
        if user_segment_id is not None:
            segment = await cls._resolve_user_segment(
                http,
                subdomain=cfg.subdomain,
                user_segment_id=user_segment_id,
                cache=cache,
            )
            if segment is None:
                raise _AclUnavailable(f"article:{article_id}:segment:{user_segment_id}")

        permissions: list[dict[str, object]] = []
        if segment is None:
            visibility = "everyone"
            permissions.append({"type": "everyone", "role": "viewer"})
        else:
            raw_user_type = segment.get("user_type")
            visibility = raw_user_type if isinstance(raw_user_type, str) else "unknown"
            if visibility == "everyone":
                permissions.append({"type": "everyone", "role": "viewer"})
            elif visibility == "staff":
                permissions.append({"type": "group", "role": "staff", "name": "zendesk_staff"})
                author_id = _as_positive_int(article.get("author_id"))
                if author_id is not None:
                    author = await cls._resolve_user(
                        http, subdomain=cfg.subdomain, user_id=author_id, cache=cache
                    )
                    if author is None:
                        raise _AclUnavailable(f"article:{article_id}:author:{author_id}")
                    author_role = author.get("role")
                    if isinstance(author_role, str) and author_role in {"agent", "admin"}:
                        entry = _user_entry(author, role="staff", inherited=False)
                        if entry is not None:
                            permissions.append(entry)

        raw_acl: dict[str, object] = {
            "resource_type": "article",
            "visibility": visibility,
            "draft": article.get("draft") is True,
            "user_segment": segment,
            "permissions": permissions,
        }
        principals = cls.map_acl(raw_acl, _effective_acl_context(ctx))

        scopes: set[str] = set()
        section_id = _as_positive_int(article.get("section_id"))
        if section_id is not None:
            scopes.add(f"section:{section_id}")
        if user_segment_id is not None:
            scopes.add(f"segment:{user_segment_id}")
        brand_id = _as_positive_int(article.get("brand_id"))
        if brand_id is not None:
            scopes.add(f"brand:{brand_id}")

        raw_title = article.get("title")
        title = (
            raw_title.strip()
            if isinstance(raw_title, str) and raw_title.strip()
            else f"Article #{article_id}"
        )
        raw_locale = article.get("locale")
        locale = raw_locale.strip() if isinstance(raw_locale, str) and raw_locale.strip() else ""
        header_parts = ["Help Center"]
        if locale:
            header_parts.append(f"Locale: {locale}")
        if section_id is not None:
            header_parts.append(f"Section: {section_id}")

        body_html = article.get("body")
        body_text = extract_html_text(body_html) if isinstance(body_html, str) else ""
        sections = [" | ".join(header_parts), f"# {title}"]
        if body_text:
            sections.append(body_text)

        return FetchedDoc(
            title=title,
            text="\n\n".join(sections),
            url=_article_deep_link(article, subdomain=cfg.subdomain, article_id=article_id),
            external_id=f"article:{article_id}",
            modified_at=_parse_iso_utc(article.get("updated_at") or article.get("created_at")),
            acl=SourceAcl(principals=principals, scope_ids=frozenset(scopes)),
            mime_type="text/plain",
        )

    @classmethod
    async def _refetch_group_tickets(
        cls,
        http: httpx.AsyncClient,
        *,
        group_id: int,
        cfg: _ZendeskConfig,
        ctx: AclMappingContext | None,
        cache: _RunCache,
        already_emitted: set[str],
        budget: int,
    ) -> tuple[list[FetchedDoc], int, bool]:
        """Re-examine tickets in ``group_id`` under a per-run cascade budget."""
        try:
            tickets, users = await api.list_group_tickets(
                http, subdomain=cfg.subdomain, group_id=group_id
            )
        except ConnectorError:
            return [], 0, False
        cache.ingest_users(users)

        docs: list[FetchedDoc] = []
        used = 0
        seen: set[int] = set()
        for ticket in tickets:
            tid = _as_positive_int(ticket.get("id"))
            if tid is None or tid in seen:
                continue
            ext_id = f"ticket:{tid}"
            if ext_id in already_emitted:
                continue
            seen.add(tid)
            if not _ticket_in_scope(ticket, cfg):
                continue
            if used >= budget:
                return docs, used, False
            used += 1
            try:
                doc = await cls._build_ticket_doc(http, ticket, cfg=cfg, ctx=ctx, cache=cache)
            except _AclUnavailable:
                return docs, used, False
            if doc is not None:
                already_emitted.add(ext_id)
                docs.append(doc)
        return docs, used, True

    @classmethod
    async def _refetch_section_articles(
        cls,
        http: httpx.AsyncClient,
        *,
        section_id: int,
        cfg: _ZendeskConfig,
        ctx: AclMappingContext | None,
        cache: _RunCache,
        already_emitted: set[str],
        budget: int,
    ) -> tuple[list[FetchedDoc], int, bool]:
        """Re-examine Help Center articles in ``section_id`` under cascade budget."""
        try:
            articles = await api.list_section_articles(
                http, subdomain=cfg.subdomain, section_id=section_id
            )
        except ConnectorError:
            return [], 0, False

        docs: list[FetchedDoc] = []
        used = 0
        seen: set[int] = set()
        for article in articles:
            aid = _as_positive_int(article.get("id"))
            if aid is None or aid in seen or cls._is_article_removed(article):
                continue
            ext_id = f"article:{aid}"
            if ext_id in already_emitted:
                continue
            seen.add(aid)
            if not _article_in_scope(article, cfg):
                continue
            if used >= budget:
                return docs, used, False
            used += 1
            try:
                doc = await cls._build_article_doc(http, article, cfg=cfg, ctx=ctx, cache=cache)
            except _AclUnavailable:
                return docs, used, False
            if doc is not None:
                already_emitted.add(ext_id)
                docs.append(doc)
        return docs, used, True


__all__ = ("ZendeskConnector", "extract_html_text")
