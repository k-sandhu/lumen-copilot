"""The Slack connector — read-only channels, threads, attachments & ACL mirror.

Issue #1125, ADR-0019 §2/§3/§4/§5. The single module boundary that talks to
Slack (ADR-0004): plain ``httpx`` against the Slack Web API and
``files.slack.com`` over the framework's guarded, authenticated ``run.http`` —
no Slack SDK, no vault/DB/infra-config access, no mutable module state.

Capabilities (auto-discovered off :class:`SlackConnector`):

* ``oauth_spec()`` — Slack OAuth 2.0 v2 endpoints + pinned hosts
  (``slack.com``, ``api.slack.com``, ``files.slack.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe via
  ``auth.test`` + ``users.info``;
* ``map_acl(raw, ctx)`` — pure, fail-closed public vs. private channel ACL
  mirroring (:mod:`app.connectors.slack.acl`);
* ``sync(source, run)`` — full enumeration of authorized public/private
  channels, thread-grouped messages with Slack deep links and user display
  names, supported file attachments, and baseline per-channel cursor map;
* ``fetch_changes(source, cursor, run)`` — incremental sync using per-channel
  ``oldest`` timestamps + membership ACL-hash change detection:
  * new messages & thread replies upsert under stable ``external_id``s;
  * ``message_deleted`` / ``tombstone`` events emit ``deleted_external_ids``;
  * archived or inaccessible channels emit ``stale_scope_ids`` (and delete
    known messages when archive history is readable);
  * channel membership/visibility changes emit ``channel_id`` in
    ``stale_scope_ids`` and re-examine channel history within a per-run budget
    (budget exhaustion or enumeration/ACL failure emits
    ``PageIntegrity.INCOMPLETE`` so the framework fails closed source-wide).
"""

from __future__ import annotations

import hashlib
import json
import re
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
from app.connectors.oauth import OAuthSpec
from app.connectors.slack import api
from app.connectors.slack.acl import map_acl as _map_acl_impl
from app.core.logging import get_logger
from app.domain.entities import Source

_MODES = ("all_channels", "selected_channels")

# Slack channel IDs start with C (public) or G (private) followed by alphanumerics.
_CHANNEL_ID_RE = re.compile(r"^[CG][A-Z0-9]{4,32}$")
_MENTION_RE = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^>]+)?>")

_CURSOR_PREFIX = "slack-v1:"
_ACL_FETCH_ATTEMPTS = 2
_CASCADE_REFETCH_BUDGET = 200
_TITLE_SNIPPET_MAX_CHARS = 96

# System/join/leave subtypes carry no user-authored knowledge.
_IGNORED_SUBTYPES = frozenset(
    {
        "channel_join",
        "channel_leave",
        "channel_topic",
        "channel_purpose",
        "channel_name",
        "channel_archive",
        "channel_unarchive",
    }
)

# Attachment MIME types handled by the ingestion pipeline (#21).
_ATTACHMENT_MIMES = frozenset(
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
_TEXT_MIMES = frozenset({"text/plain", "text/markdown", "text/csv"})


@dataclass(frozen=True, slots=True)
class _SlackConfig:
    mode: str
    channel_ids: tuple[str, ...]
    include_private: bool
    include_attachments: bool


@dataclass(frozen=True, slots=True)
class _SlackUser:
    user_id: str
    display_name: str
    email: str | None
    deleted: bool
    is_bot: bool


@dataclass(slots=True)
class _UserDirectory:
    """Call-local Slack user lookup cache (allocated per run, never retained)."""

    by_id: dict[str, _SlackUser] = field(default_factory=dict)
    unreadable: set[str] = field(default_factory=set)

    async def get(self, http: httpx.AsyncClient, user_id: str) -> _SlackUser | None:
        if user_id in self.by_id:
            return self.by_id[user_id]
        if user_id in self.unreadable:
            return None
        try:
            raw = await api.get_user_info(http, user_id)
        except ConnectorError:
            self.unreadable.add(user_id)
            return None
        profile = raw.get("profile")
        profile_dict = profile if isinstance(profile, dict) else {}
        display_name = (
            _non_empty_str(profile_dict.get("display_name"))
            or _non_empty_str(profile_dict.get("real_name"))
            or _non_empty_str(raw.get("real_name"))
            or _non_empty_str(raw.get("name"))
            or user_id
        )
        email = _non_empty_str(profile_dict.get("email"))
        user = _SlackUser(
            user_id=user_id,
            display_name=display_name,
            email=email,
            deleted=bool(raw.get("deleted")),
            is_bot=bool(raw.get("is_bot")),
        )
        self.by_id[user_id] = user
        return user


@dataclass(frozen=True, slots=True)
class _ChannelCursor:
    oldest: str
    acl_hash: str


class _ChannelAclUnavailable(Exception):
    """Channel membership/ACL could not be read this run — fail closed."""


def _non_empty_str(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _parse_config(config: Mapping[str, object]) -> _SlackConfig:
    mode = config.get("mode")
    if mode not in _MODES:
        raise ConnectorConfigError(f"slack mode must be one of {_MODES}")
    include_attachments = config.get("include_attachments", True)
    if not isinstance(include_attachments, bool):
        raise ConnectorConfigError("include_attachments must be a boolean")
    if mode == "all_channels":
        if config.get("channel_ids") is not None:
            raise ConnectorConfigError("all_channels mode takes no channel_ids")
        include_private = config.get("include_private", True)
        if not isinstance(include_private, bool):
            raise ConnectorConfigError("include_private must be a boolean")
        return _SlackConfig(
            mode="all_channels",
            channel_ids=(),
            include_private=include_private,
            include_attachments=include_attachments,
        )
    # selected_channels
    if config.get("include_private") is not None:
        raise ConnectorConfigError("selected_channels mode takes no include_private flag")
    raw_ids = config.get("channel_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ConnectorConfigError("selected_channels mode requires a non-empty channel_ids list")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_ids:
        if not isinstance(item, str) or not _CHANNEL_ID_RE.match(item.strip()):
            raise ConnectorConfigError(
                "each Slack channel_id must be a valid Slack channel ID (e.g. C01234567)"
            )
        cid = item.strip()
        if cid not in seen:
            seen.add(cid)
            cleaned.append(cid)
    return _SlackConfig(
        mode="selected_channels",
        channel_ids=tuple(cleaned),
        include_private=True,
        include_attachments=include_attachments,
    )


def _encode_cursor(channels: Mapping[str, _ChannelCursor]) -> str:
    payload = {
        "channels": {
            cid: {"oldest": state.oldest, "acl_hash": state.acl_hash}
            for cid, state in sorted(channels.items())
        }
    }
    return f"{_CURSOR_PREFIX}{json.dumps(payload, separators=(',', ':'), sort_keys=True)}"


def _decode_cursor(cursor: str) -> dict[str, _ChannelCursor]:
    """Parse a stored Slack cursor; raise :class:`CursorExpiredError` if invalid."""
    if not isinstance(cursor, str) or not cursor.startswith(_CURSOR_PREFIX):
        raise CursorExpiredError("slack cursor format is unrecognized or expired")
    raw_json = cursor[len(_CURSOR_PREFIX) :]
    try:
        data = json.loads(raw_json)
    except ValueError as exc:
        raise CursorExpiredError("slack cursor payload is corrupted") from exc
    if not isinstance(data, dict):
        raise CursorExpiredError("slack cursor payload must be an object")
    channels_raw = data.get("channels")
    if not isinstance(channels_raw, dict):
        raise CursorExpiredError("slack cursor is missing channels map")
    parsed: dict[str, _ChannelCursor] = {}
    for cid, entry in channels_raw.items():
        if not isinstance(cid, str) or not cid or not isinstance(entry, dict):
            raise CursorExpiredError("slack cursor contains a malformed channel entry")
        oldest = entry.get("oldest")
        acl_hash = entry.get("acl_hash")
        if not isinstance(oldest, str) or not isinstance(acl_hash, str):
            raise CursorExpiredError("slack cursor channel entry missing oldest/acl_hash")
        parsed[cid] = _ChannelCursor(oldest=oldest, acl_hash=acl_hash)
    return parsed


def _ts_key(ts: str) -> tuple[int, int]:
    """Compare Slack timestamps (``seconds.micros``) deterministically."""
    if "." in ts:
        sec_s, frac_s = ts.split(".", 1)
    else:
        sec_s, frac_s = ts, "0"
    try:
        return (int(sec_s), int(frac_s.ljust(6, "0")[:6]))
    except ValueError:
        return (0, 0)


def _ts_to_datetime(ts: object) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=UTC)
    except (ValueError, OSError, OverflowError):
        return None


def _epoch_to_datetime(value: object) -> datetime | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC)
        except (ValueError, OSError, OverflowError):
            return None
    return None


def _deep_link(workspace_url: str, channel_id: str, ts: str) -> str:
    base = workspace_url.rstrip("/")
    compact_ts = ts.replace(".", "")
    return f"{base}/archives/{channel_id}/p{compact_ts}"


def _workspace_base_url(identity: Mapping[str, Any]) -> str:
    raw_url = identity.get("url")
    if isinstance(raw_url, str) and raw_url.startswith("https://"):
        return raw_url.rstrip("/")
    return "https://slack.com"


def _acl_hash(raw_acl: Mapping[str, object]) -> str:
    """Deterministic fingerprint of a channel's raw ACL for cascade detection."""
    serialized = json.dumps(raw_acl, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _snippet(text: str) -> str:
    first_line = " ".join(text.splitlines()[:1]).strip()
    if not first_line:
        return "Message"
    if len(first_line) <= _TITLE_SNIPPET_MAX_CHARS:
        return first_line
    return f"{first_line[: _TITLE_SNIPPET_MAX_CHARS - 1]}…"


def _effective_acl_context(ctx: AclMappingContext | None) -> AclMappingContext:
    if ctx is not None:
        return ctx
    return AclMappingContext(
        email_to_user_id=MappingProxyType({}),
        evaluated_at=datetime.fromtimestamp(0, tz=UTC),
    )


@dataclass(frozen=True, eq=False, repr=False)
class SlackConnector:
    """The managed read-only Slack connector (ADR-0019, #1125)."""

    name = "slack"

    # --- config + OAuth capability -------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalize the Slack source config (INV-8)."""
        cfg = _parse_config(config)
        if cfg.mode == "all_channels":
            return {
                "mode": "all_channels",
                "include_private": cfg.include_private,
                "include_attachments": cfg.include_attachments,
            }
        return {
            "mode": "selected_channels",
            "channel_ids": list(cfg.channel_ids),
            "include_attachments": cfg.include_attachments,
        }

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Slack OAuth 2.0 v2 endpoints + pinned hosts (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://slack.com/oauth/v2/authorize",
            token_url="https://slack.com/api/oauth.v2.access",
            scopes=(
                "channels:read",
                "channels:history",
                "groups:read",
                "groups:history",
                "users:read",
                "users:read.email",
                "files:read",
            ),
            client_id=get_settings().slack_oauth_client_id,
            client_secret=get_settings().slack_oauth_client_secret,
            allowed_hosts=(
                "slack.com",
                "api.slack.com",
                "files.slack.com",
            ),
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange identity probe via ``auth.test`` + ``users.info``."""
        return await api.fetch_account_email(http)

    # --- ACL capability (pure) -----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed Slack channel ACL mapper (see ``acl.py``)."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe via ``auth.test``; reports faults, never raises."""
        try:
            identity = await api.auth_test(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports faults as health
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        team = _non_empty_str(identity.get("team")) or _non_empty_str(identity.get("team_id"))
        return ConnectorHealth(healthy=True, detail=team)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full enumeration of configured Slack channels with ACL mirroring."""
        from app.core.config import get_settings

        cap = get_settings().slack_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = _effective_acl_context(run.acl_context)
        users = _UserDirectory()

        identity = await api.auth_test(run.http)
        workspace_url = _workspace_base_url(identity)
        channels = await cls._discover_channels(run.http, cfg)

        docs: list[FetchedDoc] = []
        cursor_map: dict[str, _ChannelCursor] = {}
        skipped = 0

        for channel in channels:
            channel_id = _non_empty_str(channel.get("id"))
            if channel_id is None:
                skipped += 1
                continue
            if channel.get("is_archived") is True:
                skipped += 1
                continue
            try:
                acl, raw_hash = await cls._build_channel_acl(run.http, channel, users, ctx)
            except _ChannelAclUnavailable:
                skipped += 1
                continue

            messages, _history_complete = await api.get_channel_history(run.http, channel_id)
            channel_docs, _deleted, max_ts, ch_skipped = await cls._render_channel_messages(
                run.http,
                channel=channel,
                messages=messages,
                workspace_url=workspace_url,
                users=users,
                acl=acl,
                include_attachments=cfg.include_attachments,
                cap=cap,
            )
            docs.extend(channel_docs)
            skipped += ch_skipped
            cursor_map[channel_id] = _ChannelCursor(oldest=max_ts or "0", acl_hash=raw_hash)

        return FullSyncResult(
            docs=tuple(docs),
            baseline_cursor=_encode_cursor(cursor_map),
            skipped_count=skipped,
        )

    # --- incremental sync ----------------------------------------------------

    @classmethod
    async def fetch_changes(
        cls, source: Source, cursor: str, run: ConnectorRun
    ) -> AsyncIterator[SyncPage]:
        """Replay per-channel message changes & membership ACL cascades."""
        from app.core.config import get_settings

        cap = get_settings().slack_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = _effective_acl_context(run.acl_context)
        # Validate cursor BEFORE any network call or yield (ADR-0019 §3).
        prev_channels = _decode_cursor(cursor)
        users = _UserDirectory()

        identity = await api.auth_test(run.http)
        workspace_url = _workspace_base_url(identity)
        current_list = await cls._discover_channels(run.http, cfg, include_archived=True)
        current_by_id: dict[str, dict[str, Any]] = {}
        for entry in current_list:
            cid = _non_empty_str(entry.get("id"))
            if cid is not None:
                current_by_id[cid] = entry

        upserts: list[FetchedDoc] = []
        deleted_ids: set[str] = set()
        stale_scopes: set[str] = set()
        next_channels: dict[str, _ChannelCursor] = {}
        refetch_budget = _CASCADE_REFETCH_BUDGET
        incomplete = False

        # 1. Channels that disappeared or were archived since the last cursor.
        for prev_cid in sorted(prev_channels):
            current = current_by_id.get(prev_cid)
            if current is None or current.get("is_archived") is True:
                stale_scopes.add(prev_cid)
                if current is not None:
                    # Archived channels remain readable via history: collect their
                    # external_ids for clean identity deletion alongside the stamp.
                    try:
                        archived_msgs, _ = await api.get_channel_history(run.http, prev_cid)
                    except ConnectorError:
                        archived_msgs = []
                    deleted_ids.update(cls._collect_external_ids(prev_cid, archived_msgs))

        # 2. Active channels in scope.
        for channel_id in sorted(current_by_id):
            channel = current_by_id[channel_id]
            if channel.get("is_archived") is True:
                continue

            try:
                acl, new_hash = await cls._build_channel_acl(run.http, channel, users, ctx)
            except _ChannelAclUnavailable:
                stale_scopes.add(channel_id)
                incomplete = True
                if channel_id in prev_channels:
                    next_channels[channel_id] = prev_channels[channel_id]
                continue

            prev = prev_channels.get(channel_id)

            if prev is not None and prev.acl_hash != new_hash:
                # Container permission change (membership/visibility): stale-stamp
                # immediately and re-examine full channel history within budget.
                stale_scopes.add(channel_id)
                try:
                    messages, history_complete = await api.get_channel_history(run.http, channel_id)
                except ConnectorError:
                    get_logger(__name__).warning(
                        "slack.cascade_enumeration_failed", channel_id=channel_id
                    )
                    incomplete = True
                    next_channels[channel_id] = prev
                    continue
                (
                    ch_docs,
                    ch_deleted,
                    max_ts,
                    _skipped,
                    budget_ok,
                ) = await cls._render_channel_messages_bounded(
                    run.http,
                    channel=channel,
                    messages=messages,
                    workspace_url=workspace_url,
                    users=users,
                    acl=acl,
                    include_attachments=cfg.include_attachments,
                    cap=cap,
                    budget=refetch_budget,
                )
                refetch_budget = max(0, refetch_budget - len(ch_docs))
                upserts.extend(ch_docs)
                deleted_ids.update(ch_deleted)
                if not budget_ok or not history_complete:
                    get_logger(__name__).warning(
                        "slack.cascade_incomplete",
                        channel_id=channel_id,
                        budget_ok=budget_ok,
                        history_complete=history_complete,
                    )
                    incomplete = True
                    next_channels[channel_id] = prev
                else:
                    effective_oldest = max_ts or prev.oldest
                    next_channels[channel_id] = _ChannelCursor(
                        oldest=effective_oldest, acl_hash=new_hash
                    )
                continue

            oldest_arg = prev.oldest if prev is not None else None
            messages, history_complete = await api.get_channel_history(
                run.http, channel_id, oldest=oldest_arg
            )
            if not history_complete:
                incomplete = True
            ch_docs, ch_deleted, max_ts, _skipped = await cls._render_channel_messages(
                run.http,
                channel=channel,
                messages=messages,
                workspace_url=workspace_url,
                users=users,
                acl=acl,
                include_attachments=cfg.include_attachments,
                cap=cap,
            )
            upserts.extend(ch_docs)
            deleted_ids.update(ch_deleted)
            prev_oldest = "0" if prev is None else prev.oldest
            effective_oldest = (
                max_ts
                if (max_ts is not None and _ts_key(max_ts) > _ts_key(prev_oldest))
                else prev_oldest
            )
            next_channels[channel_id] = _ChannelCursor(oldest=effective_oldest, acl_hash=new_hash)

        yield SyncPage(
            upserts=tuple(upserts),
            deleted_external_ids=frozenset(deleted_ids),
            next_cursor=_encode_cursor(next_channels),
            stale_scope_ids=frozenset(stale_scopes),
            integrity=PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE,
        )

    # --- helpers -------------------------------------------------------------

    @classmethod
    async def _discover_channels(
        cls,
        http: httpx.AsyncClient,
        cfg: _SlackConfig,
        *,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        if cfg.mode == "all_channels":
            types = "public_channel,private_channel" if cfg.include_private else "public_channel"
            channels = await api.list_channels(
                http, types=types, exclude_archived=not include_archived
            )
            # Exclude IMs/MPIMs defensively (DMs are out of scope in #1125).
            return [
                ch
                for ch in channels
                if ch.get("is_im") is not True and ch.get("is_mpim") is not True
            ]

        resolved: list[dict[str, Any]] = []
        for cid in cfg.channel_ids:
            try:
                channel = await api.get_channel_info(http, cid)
            except ConnectorError as exc:
                if exc.code == "slack_channel_inaccessible":
                    # Channel was deleted or the bot was removed; caller detects
                    # absence against prev_channels and stale-stamps it.
                    continue
                raise
            if channel.get("is_im") is True or channel.get("is_mpim") is True:
                continue
            resolved.append(channel)
        return resolved

    @classmethod
    async def _build_channel_acl(
        cls,
        http: httpx.AsyncClient,
        channel: Mapping[str, Any],
        users: _UserDirectory,
        ctx: AclMappingContext,
    ) -> tuple[SourceAcl, str]:
        """Resolve channel membership into a mirrored :class:`SourceAcl` + hash."""
        channel_id = str(channel.get("id", ""))
        is_private = channel.get("is_private") is True
        is_ext_shared = channel.get("is_ext_shared") is True or channel.get("is_shared") is True

        member_ids = await cls._fetch_members_with_retry(http, channel_id)
        if member_ids is None:
            raise _ChannelAclUnavailable(channel_id)

        grants: list[dict[str, object]] = []
        # Standard internal public channels grant workspace-wide access plus
        # attested members; private or externally shared channels restrict to
        # direct attested channel members only.
        if not is_private and not is_ext_shared:
            grants.append({"type": "public", "role": "member"})

        for uid in sorted(set(member_ids)):
            user = await users.get(http, uid)
            if user is None:
                continue
            if user.is_bot or user.deleted or user.email is None:
                continue
            grants.append(
                {
                    "type": "user",
                    "role": "member",
                    "email": user.email.casefold(),
                    "deleted": user.deleted,
                    "is_bot": user.is_bot,
                    "inherited": False,
                }
            )

        raw_acl: dict[str, object] = {
            "channel_type": "private" if is_private else "public",
            "is_private": is_private,
            "grants": grants,
        }
        principals = cls.map_acl(raw_acl, ctx)
        return SourceAcl(principals=principals, scope_ids=frozenset({channel_id})), _acl_hash(
            raw_acl
        )

    @classmethod
    async def _fetch_members_with_retry(
        cls, http: httpx.AsyncClient, channel_id: str
    ) -> list[str] | None:
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                return await api.list_channel_members(http, channel_id)
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "slack.acl_fetch_failed", channel_id=channel_id, code=exc.code
                    )
                    return None
        return None  # pragma: no cover

    @classmethod
    async def _render_channel_messages(
        cls,
        http: httpx.AsyncClient,
        *,
        channel: Mapping[str, Any],
        messages: list[dict[str, Any]],
        workspace_url: str,
        users: _UserDirectory,
        acl: SourceAcl,
        include_attachments: bool,
        cap: int,
    ) -> tuple[list[FetchedDoc], set[str], str | None, int]:
        docs, deleted, max_ts, skipped, _ok = await cls._render_channel_messages_bounded(
            http,
            channel=channel,
            messages=messages,
            workspace_url=workspace_url,
            users=users,
            acl=acl,
            include_attachments=include_attachments,
            cap=cap,
            budget=None,
        )
        return docs, deleted, max_ts, skipped

    @classmethod
    async def _render_channel_messages_bounded(
        cls,
        http: httpx.AsyncClient,
        *,
        channel: Mapping[str, Any],
        messages: list[dict[str, Any]],
        workspace_url: str,
        users: _UserDirectory,
        acl: SourceAcl,
        include_attachments: bool,
        cap: int,
        budget: int | None,
    ) -> tuple[list[FetchedDoc], set[str], str | None, int, bool]:
        channel_id = str(channel.get("id", ""))
        channel_name = _non_empty_str(channel.get("name")) or channel_id

        docs: list[FetchedDoc] = []
        deleted_ids: set[str] = set()
        max_ts: str | None = None
        skipped = 0
        seen_threads: set[str] = set()

        # Sort oldest → newest for deterministic output.
        ordered = sorted(
            messages,
            key=lambda m: _ts_key(str(m.get("ts") or "0")),
        )

        for msg in ordered:
            ts = _non_empty_str(msg.get("ts"))
            if ts is not None and (max_ts is None or _ts_key(ts) > _ts_key(max_ts)):
                max_ts = ts

            subtype = msg.get("subtype")
            if subtype == "message_deleted":
                deleted_ts = _non_empty_str(msg.get("deleted_ts")) or ts
                if deleted_ts is not None:
                    deleted_ids.add(f"slack:{channel_id}:msg:{deleted_ts}")
                continue
            if subtype == "tombstone":
                if ts is not None:
                    deleted_ids.add(f"slack:{channel_id}:msg:{ts}")
                continue
            if isinstance(subtype, str) and subtype in _IGNORED_SUBTYPES:
                continue
            if ts is None:
                skipped += 1
                continue

            if budget is not None and len(docs) >= budget:
                return docs, deleted_ids, max_ts, skipped, False

            thread_ts = _non_empty_str(msg.get("thread_ts"))
            reply_count = msg.get("reply_count")
            has_replies = (isinstance(reply_count, int) and reply_count > 0) or (
                thread_ts is not None and thread_ts != ts
            )
            root_ts = thread_ts if (has_replies and thread_ts is not None) else ts
            if root_ts in seen_threads:
                continue
            seen_threads.add(root_ts)

            if has_replies:
                thread_messages = await api.get_thread_replies(http, channel_id, root_ts)
                if not thread_messages:
                    thread_messages = [msg]
            else:
                thread_messages = [msg]

            # Update max_ts with any thread reply timestamp too.
            for item in thread_messages:
                item_ts = _non_empty_str(item.get("ts"))
                if item_ts is not None and (max_ts is None or _ts_key(item_ts) > _ts_key(max_ts)):
                    max_ts = item_ts

            doc = await cls._build_thread_doc(
                http,
                channel_id=channel_id,
                channel_name=channel_name,
                root_ts=root_ts,
                thread_messages=thread_messages,
                workspace_url=workspace_url,
                users=users,
                acl=acl,
            )
            if doc is not None:
                docs.append(doc)
            else:
                skipped += 1

            if include_attachments:
                att_docs, att_skipped = await cls._collect_attachments(
                    http,
                    channel_id=channel_id,
                    channel_name=channel_name,
                    root_ts=root_ts,
                    thread_messages=thread_messages,
                    workspace_url=workspace_url,
                    acl=acl,
                    cap=cap,
                )
                for att in att_docs:
                    if budget is not None and len(docs) >= budget:
                        return docs, deleted_ids, max_ts, skipped + att_skipped, False
                    docs.append(att)
                skipped += att_skipped

        return docs, deleted_ids, max_ts, skipped, True

    @classmethod
    async def _build_thread_doc(
        cls,
        http: httpx.AsyncClient,
        *,
        channel_id: str,
        channel_name: str,
        root_ts: str,
        thread_messages: list[dict[str, Any]],
        workspace_url: str,
        users: _UserDirectory,
        acl: SourceAcl,
    ) -> FetchedDoc | None:
        lines: list[str] = []
        first_body = ""
        latest_ts = root_ts

        sorted_msgs = sorted(thread_messages, key=lambda m: _ts_key(str(m.get("ts") or "0")))
        for item in sorted_msgs:
            item_ts = _non_empty_str(item.get("ts")) or root_ts
            if _ts_key(item_ts) > _ts_key(latest_ts):
                latest_ts = item_ts
            raw_text = item.get("text")
            body = raw_text.strip() if isinstance(raw_text, str) else ""
            if not body:
                continue
            resolved_body = await cls._resolve_mentions(http, body, users)
            if not first_body:
                first_body = resolved_body
            author = await cls._author_name(http, item, users)
            dt = _ts_to_datetime(item_ts)
            stamp = dt.strftime("%Y-%m-%d %H:%M UTC") if dt is not None else item_ts
            lines.append(f"[{stamp}] {author}: {resolved_body}")

        if not lines:
            return None

        header = f"#{channel_name}"
        if len(sorted_msgs) > 1:
            header = f"#{channel_name} (thread, {len(lines)} messages)"
        full_text = f"{header}\n\n" + "\n".join(lines)
        title = f"#{channel_name}: {_snippet(first_body)}"

        return FetchedDoc(
            title=title,
            text=full_text,
            url=_deep_link(workspace_url, channel_id, root_ts),
            external_id=f"slack:{channel_id}:msg:{root_ts}",
            modified_at=_ts_to_datetime(latest_ts),
            acl=acl,
            data=None,
            mime_type="text/plain",
        )

    @classmethod
    async def _collect_attachments(
        cls,
        http: httpx.AsyncClient,
        *,
        channel_id: str,
        channel_name: str,
        root_ts: str,
        thread_messages: list[dict[str, Any]],
        workspace_url: str,
        acl: SourceAcl,
        cap: int,
    ) -> tuple[list[FetchedDoc], int]:
        docs: list[FetchedDoc] = []
        skipped = 0
        seen_files: set[str] = set()
        fallback_url = _deep_link(workspace_url, channel_id, root_ts)

        for item in thread_messages:
            files = item.get("files")
            if not isinstance(files, list):
                continue
            for file_obj in files:
                if not isinstance(file_obj, dict):
                    continue
                file_id = _non_empty_str(file_obj.get("id"))
                if file_id is None or file_id in seen_files:
                    continue
                seen_files.add(file_id)

                mime = _non_empty_str(file_obj.get("mimetype"))
                if mime is None or mime not in _ATTACHMENT_MIMES:
                    get_logger(__name__).info(
                        "slack.skip_unsupported_attachment", file_id=file_id, mime=mime
                    )
                    skipped += 1
                    continue

                declared_size = file_obj.get("size")
                if (
                    isinstance(declared_size, int)
                    and not isinstance(declared_size, bool)
                    and declared_size > cap
                ):
                    get_logger(__name__).info(
                        "slack.skip_oversize_attachment", file_id=file_id, size=declared_size
                    )
                    skipped += 1
                    continue

                download_url = _non_empty_str(
                    file_obj.get("url_private_download")
                ) or _non_empty_str(file_obj.get("url_private"))
                if download_url is None:
                    skipped += 1
                    continue

                payload = await api.download_file(http, download_url, max_bytes=cap)
                if payload is None:
                    get_logger(__name__).info("slack.skip_attachment_download", file_id=file_id)
                    skipped += 1
                    continue

                file_name = (
                    _non_empty_str(file_obj.get("title"))
                    or _non_empty_str(file_obj.get("name"))
                    or file_id
                )
                permalink = _non_empty_str(file_obj.get("permalink"))
                doc_url = (
                    permalink
                    if (permalink is not None and permalink.startswith("https://"))
                    else fallback_url
                )
                modified_at = _epoch_to_datetime(file_obj.get("timestamp")) or _epoch_to_datetime(
                    file_obj.get("created")
                )

                if mime in _TEXT_MIMES:
                    docs.append(
                        FetchedDoc(
                            title=f"#{channel_name} / {file_name}",
                            text=payload.decode("utf-8", errors="replace"),
                            url=doc_url,
                            external_id=f"slack:{channel_id}:file:{file_id}",
                            modified_at=modified_at,
                            acl=acl,
                            data=None,
                            mime_type="text/plain",
                        )
                    )
                else:
                    docs.append(
                        FetchedDoc(
                            title=f"#{channel_name} / {file_name}",
                            text="",
                            url=doc_url,
                            external_id=f"slack:{channel_id}:file:{file_id}",
                            modified_at=modified_at,
                            acl=acl,
                            data=payload,
                            mime_type=mime,
                        )
                    )
        return docs, skipped

    @classmethod
    async def _author_name(
        cls, http: httpx.AsyncClient, message: Mapping[str, Any], users: _UserDirectory
    ) -> str:
        uid = _non_empty_str(message.get("user"))
        if uid is not None:
            user = await users.get(http, uid)
            if user is not None:
                return user.display_name
            return uid
        username = _non_empty_str(message.get("username"))
        if username is not None:
            return username
        return "Unknown"

    @classmethod
    async def _resolve_mentions(
        cls, http: httpx.AsyncClient, text: str, users: _UserDirectory
    ) -> str:
        matches = list(_MENTION_RE.finditer(text))
        if not matches:
            return text
        resolved = text
        for uid in sorted({m.group(1) for m in matches}):
            user = await users.get(http, uid)
            if user is not None:
                resolved = re.sub(
                    rf"<@{re.escape(uid)}(?:\|[^>]+)?>",
                    f"@{user.display_name}",
                    resolved,
                )
        return resolved

    @staticmethod
    def _collect_external_ids(channel_id: str, messages: list[dict[str, Any]]) -> set[str]:
        ids: set[str] = set()
        for msg in messages:
            ts = _non_empty_str(msg.get("ts"))
            if ts is not None:
                ids.add(f"slack:{channel_id}:msg:{ts}")
            files = msg.get("files")
            if isinstance(files, list):
                for file_obj in files:
                    if isinstance(file_obj, dict):
                        fid = _non_empty_str(file_obj.get("id"))
                        if fid is not None:
                            ids.add(f"slack:{channel_id}:file:{fid}")
        return ids


__all__ = ("SlackConnector",)
