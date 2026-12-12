"""The Microsoft Teams connector — read-only sync, ACL mirroring & Graph delta sync.

Issue #1149, ADR-0019 §2/§3/§5. The single module boundary that talks to
Microsoft Teams / Microsoft Graph (ADR-0004): plain httpx against Microsoft
Graph v1.0 over the framework's guarded, authenticated ``run.http`` — no vendor
SDK, no vault/DB/config-secret access from connector code (ADR-0019 §4
prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Microsoft Entra ID OAuth 2.0 endpoints + pinned host set
  (``login.microsoftonline.com``, ``graph.microsoft.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe
  (``GET /v1.0/me``);
* ``sync(source, run)`` — full read-only enumeration of configured teams and
  channels (grouped threads with replies, Teams ``webUrl`` deep links,
  supported channel files under byte cap), capturing Graph delta links +
  membership hashes as the baseline cursor;
* ``fetch_changes(source, cursor, run)`` — incremental Graph channel messages
  delta replay yielding atomic :class:`SyncPage` batches, handling deleted
  messages (``@removed`` / ``deletedDateTime``), team/channel membership change
  cascades (``stale_scope_ids`` + budget-bounded thread/file re-examination),
  and fail-closed ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed standard vs private/shared channel
  membership ACL mirroring (:mod:`app.connectors.msteams.acl`).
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
from app.connectors.msteams import api
from app.connectors.msteams.acl import (
    DIRECT_ONLY_MEMBERSHIP_TYPES,
    KNOWN_MEMBERSHIP_TYPES,
)
from app.connectors.msteams.acl import map_acl as _map_acl_impl
from app.connectors.oauth import OAuthSpec
from app.core.logging import get_logger
from app.domain.entities import Source

# Validation patterns preventing path traversal and query injection.
_TEAM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_CHANNEL_ID_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,256}$")

# Whitespace normalization for extracted Teams HTML messages.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Supported channel file MIME types passed through to Lumen's ingestion pipeline.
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

# Tags whose contents are never readable prose in Teams HTML message bodies.
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "attachment"})

_HEADING_LEVELS = MappingProxyType({"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6})

_BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "br",
        "section",
        "article",
        "blockquote",
        "pre",
        "tr",
    }
)

# Bounded ACL-fetch retries per private/shared channel (ADR-0019 §2 fail closed).
_ACL_FETCH_ATTEMPTS = 2

# Cascade re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Cursor schema version.
_CURSOR_VERSION = 1

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "team_ids",
        "channel_ids",
        "include_private_channels",
        "include_files",
        "include_replies",
        "collection_id",
    }
)


class _AclUnavailable(Exception):
    """A channel's direct membership could not be fetched (fail closed)."""


@dataclass(frozen=True, slots=True)
class _MsTeamsConfig:
    """Validated Microsoft Teams source configuration."""

    team_ids: tuple[str, ...]
    channel_ids: tuple[str, ...] | None
    include_private_channels: bool
    include_files: bool
    include_replies: bool


class _TeamsHtmlExtractor(HTMLParser):
    """Extract clean readable text from Teams HTML message bodies (call-local, P3)."""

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


def extract_message_body(body: object) -> str:
    """Extract clean readable text from a Graph chatMessage ``body`` object."""
    if not isinstance(body, Mapping):
        return ""
    content = body.get("content")
    if not isinstance(content, str) or not content.strip():
        return ""
    content_type = body.get("contentType")
    if isinstance(content_type, str) and content_type.lower() == "text":
        return _normalize_ws(content)
    parser = _TeamsHtmlExtractor()
    parser.feed(content)
    parser.close()
    return _normalize_ws(parser.text())


def _parse_config(config: Mapping[str, object]) -> _MsTeamsConfig:
    """Validate and parse Microsoft Teams connector config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown msteams config keys: {', '.join(unknown)}")

    raw_teams = config.get("team_ids")
    if not isinstance(raw_teams, list) or not raw_teams:
        raise ConnectorConfigError("team_ids must be a non-empty list of Microsoft Teams IDs")

    seen_teams: set[str] = set()
    normalized_teams: list[str] = []
    for item in raw_teams:
        if not isinstance(item, str):
            raise ConnectorConfigError("each team_ids entry must be a string")
        team_id = item.strip()
        if not _TEAM_ID_RE.match(team_id):
            raise ConnectorConfigError(f"invalid msteams team_id {item!r}")
        if team_id not in seen_teams:
            seen_teams.add(team_id)
            normalized_teams.append(team_id)

    raw_channels = config.get("channel_ids")
    normalized_channels: tuple[str, ...] | None = None
    if raw_channels is not None:
        if not isinstance(raw_channels, list) or not raw_channels:
            raise ConnectorConfigError("channel_ids must be a non-empty list of channel IDs")
        seen_channels: set[str] = set()
        channel_list: list[str] = []
        for item in raw_channels:
            if not isinstance(item, str):
                raise ConnectorConfigError("each channel_ids entry must be a string")
            channel_id = item.strip()
            if not _CHANNEL_ID_RE.match(channel_id):
                raise ConnectorConfigError(f"invalid msteams channel_id {item!r}")
            if channel_id not in seen_channels:
                seen_channels.add(channel_id)
                channel_list.append(channel_id)
        normalized_channels = tuple(channel_list)

    include_private = config.get("include_private_channels", True)
    if not isinstance(include_private, bool):
        raise ConnectorConfigError("include_private_channels must be a boolean")

    include_files = config.get("include_files", True)
    if not isinstance(include_files, bool):
        raise ConnectorConfigError("include_files must be a boolean")

    include_replies = config.get("include_replies", True)
    if not isinstance(include_replies, bool):
        raise ConnectorConfigError("include_replies must be a boolean")

    return _MsTeamsConfig(
        team_ids=tuple(normalized_teams),
        channel_ids=normalized_channels,
        include_private_channels=include_private,
        include_files=include_files,
        include_replies=include_replies,
    )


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


def _channel_key(team_id: str, channel_id: str) -> str:
    return f"{team_id}:{channel_id}"


def _channel_scope_id(team_id: str, channel_id: str) -> str:
    return f"channel:{team_id}:{channel_id}"


def _thread_external_id(team_id: str, channel_id: str, message_id: str) -> str:
    return f"thread:{team_id}:{channel_id}:{message_id}"


def _file_external_id(team_id: str, channel_id: str, item_id: str) -> str:
    return f"file:{team_id}:{channel_id}:{item_id}"


def _canonical_member_digest_row(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic projection of one member entry for cascade hash comparison."""
    roles = entry.get("roles")
    normalized_roles = sorted(str(r) for r in roles) if isinstance(roles, list) else []
    email = entry.get("email")
    return {
        "odata": str(entry.get("@odata.type", "")),
        "type": str(entry.get("type", "")),
        "email": email.casefold() if isinstance(email, str) else "",
        "roles": normalized_roles,
        "deleted": bool(entry.get("deleted") or entry.get("removed")),
        "has_expiry": "expirationTime" in entry,
        "has_view": "view" in entry,
    }


def _compute_membership_hash(
    *,
    membership_type: str,
    team_members: list[dict[str, Any]],
    channel_members: list[dict[str, Any]],
) -> str:
    """Stable SHA-256 digest of a channel's authoritative membership state."""
    relevant = channel_members if membership_type in DIRECT_ONLY_MEMBERSHIP_TYPES else team_members
    rows = sorted(
        (_canonical_member_digest_row(m) for m in relevant),
        key=lambda row: json.dumps(row, sort_keys=True),
    )
    payload = json.dumps(
        {"membership_type": membership_type, "members": rows},
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _encode_cursor(
    team_ids: tuple[str, ...],
    channels: Mapping[str, Mapping[str, str | None]],
) -> str:
    ordered_channels: dict[str, dict[str, str | None]] = {}
    for key in sorted(channels):
        state = channels[key]
        ordered_channels[key] = {
            "delta_link": state.get("delta_link"),
            "last_modified": state.get("last_modified"),
            "membership_hash": state.get("membership_hash"),
        }
    return json.dumps(
        {
            "v": _CURSOR_VERSION,
            "teams": list(team_ids),
            "channels": ordered_channels,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(
    cursor: str, *, expected_teams: tuple[str, ...]
) -> dict[str, dict[str, str | None]]:
    """Decode and validate a Teams incremental cursor; raises CursorExpiredError on mismatch."""
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("msteams cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("msteams cursor version mismatch")

    teams = parsed.get("teams")
    if not isinstance(teams, list) or tuple(teams) != expected_teams:
        raise CursorExpiredError("msteams cursor team scope changed")

    raw_channels = parsed.get("channels")
    if not isinstance(raw_channels, dict):
        raise CursorExpiredError("msteams cursor missing channels map")

    decoded: dict[str, dict[str, str | None]] = {}
    for key, value in raw_channels.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            raise CursorExpiredError("msteams cursor contains malformed channel state")
        delta_link = value.get("delta_link")
        if delta_link is not None:
            if not isinstance(delta_link, str) or not delta_link:
                raise CursorExpiredError("msteams cursor has invalid delta_link")
            api.validate_graph_url(delta_link, as_cursor=True)
        last_modified = value.get("last_modified")
        if last_modified is not None and (
            not isinstance(last_modified, str) or _parse_iso_utc(last_modified) is None
        ):
            raise CursorExpiredError("msteams cursor has invalid last_modified timestamp")
        membership_hash = value.get("membership_hash")
        if membership_hash is not None and not isinstance(membership_hash, str):
            raise CursorExpiredError("msteams cursor has invalid membership_hash")
        decoded[key] = {
            "delta_link": delta_link,
            "last_modified": last_modified,
            "membership_hash": membership_hash,
        }
    return decoded


def _is_valid_https_url(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    parsed = urlsplit(value.strip())
    return parsed.scheme == "https" and bool(parsed.hostname) and "@" not in parsed.netloc


def _message_deep_link(
    message: Mapping[str, Any],
    *,
    team_id: str,
    channel_id: str,
    message_id: str,
) -> str:
    """Return Teams ``webUrl`` deep link, or a canonical Teams message link fallback."""
    web_url = message.get("webUrl")
    if _is_valid_https_url(web_url):
        assert isinstance(web_url, str)
        return web_url.strip()
    return (
        f"https://teams.microsoft.com/l/message/"
        f"{quote(channel_id, safe='')}/{quote(message_id, safe='')}"
        f"?groupId={quote(team_id, safe='')}&parentMessageId={quote(message_id, safe='')}"
    )


def _file_deep_link(
    drive_item: Mapping[str, Any],
    *,
    channel: Mapping[str, Any],
    team_id: str,
    channel_id: str,
    item_id: str,
) -> str:
    web_url = drive_item.get("webUrl")
    if _is_valid_https_url(web_url):
        assert isinstance(web_url, str)
        return web_url.strip()
    channel_url = channel.get("webUrl")
    if _is_valid_https_url(channel_url):
        assert isinstance(channel_url, str)
        return f"{channel_url.strip()}#file-{quote(item_id, safe='')}"
    return (
        f"https://teams.microsoft.com/l/channel/"
        f"{quote(channel_id, safe='')}/files?groupId={quote(team_id, safe='')}"
        f"#file-{quote(item_id, safe='')}"
    )


def _message_author(message: Mapping[str, Any]) -> str:
    sender = message.get("from")
    if isinstance(sender, Mapping):
        user = sender.get("user")
        if isinstance(user, Mapping):
            display = user.get("displayName")
            if isinstance(display, str) and display.strip():
                return display.strip()
        app_info = sender.get("application")
        if isinstance(app_info, Mapping):
            display = app_info.get("displayName")
            if isinstance(display, str) and display.strip():
                return display.strip()
    return "Unknown"


def _message_timestamp(message: Mapping[str, Any]) -> datetime | None:
    return _parse_iso_utc(message.get("lastModifiedDateTime")) or _parse_iso_utc(
        message.get("createdDateTime")
    )


def _is_deleted_message(message: Mapping[str, Any]) -> bool:
    return message.get("@removed") is not None or message.get("deletedDateTime") is not None


def _is_system_event(message: Mapping[str, Any]) -> bool:
    return message.get("messageType") == "systemEventMessage"


def _drive_item_mime_and_size(item: Mapping[str, Any]) -> tuple[str | None, int | None]:
    file_facet = item.get("file")
    if not isinstance(file_facet, Mapping):
        return None, None
    raw_mime = file_facet.get("mimeType")
    mime = (
        raw_mime.split(";", 1)[0].strip().lower()
        if isinstance(raw_mime, str) and raw_mime.strip()
        else None
    )
    raw_size = item.get("size")
    size = raw_size if isinstance(raw_size, int) and raw_size >= 0 else None
    return mime, size


def _build_thread_doc(
    root_message: Mapping[str, Any],
    replies: list[dict[str, Any]],
    *,
    team_id: str,
    team_name: str,
    channel_id: str,
    channel_name: str,
    membership_type: str,
    principals: frozenset[str],
    scope_ids: frozenset[str],
) -> FetchedDoc | None:
    """Group a root channel message and its live replies into one :class:`FetchedDoc`."""
    message_id = root_message.get("id")
    if not isinstance(message_id, str) or not message_id:
        return None
    if _is_deleted_message(root_message) or _is_system_event(root_message):
        return None

    root_body = extract_message_body(root_message.get("body"))
    raw_subject = root_message.get("subject")
    subject = raw_subject.strip() if isinstance(raw_subject, str) and raw_subject.strip() else ""

    live_replies: list[tuple[datetime | None, str, str]] = []
    latest_ts = _message_timestamp(root_message)
    for reply in replies:
        if _is_deleted_message(reply) or _is_system_event(reply):
            continue
        reply_text = extract_message_body(reply.get("body"))
        if not reply_text:
            continue
        reply_ts = _message_timestamp(reply)
        if reply_ts is not None and (latest_ts is None or reply_ts > latest_ts):
            latest_ts = reply_ts
        live_replies.append((reply_ts, _message_author(reply), reply_text))

    if not subject and not root_body and not live_replies:
        return None

    live_replies.sort(
        key=lambda item: item[0] if item[0] is not None else datetime.fromtimestamp(0, tz=UTC)
    )

    if subject:
        title = subject
    elif root_body:
        first_line = root_body.splitlines()[0][:80]
        title = f"{team_name} / #{channel_name}: {first_line}"
    else:
        title = f"{team_name} / #{channel_name}: Thread {message_id}"

    root_ts_label = _format_iso_utc(latest_ts) if latest_ts is not None else ""
    root_created = _parse_iso_utc(root_message.get("createdDateTime"))
    root_stamp = _format_iso_utc(root_created) if root_created is not None else root_ts_label
    root_author = _message_author(root_message)

    header = f"Team: {team_name} | Channel: #{channel_name} ({membership_type})"
    sections = [header, f"# {title}"]
    if root_body:
        prefix = f"[{root_stamp}] {root_author}: " if root_stamp else f"{root_author}: "
        sections.append(prefix + root_body)
    if live_replies:
        reply_lines: list[str] = []
        for reply_ts, reply_author, reply_text in live_replies:
            stamp = _format_iso_utc(reply_ts) if reply_ts is not None else ""
            prefix = f"[{stamp}] {reply_author}: " if stamp else f"{reply_author}: "
            reply_lines.append(prefix + reply_text)
        sections.append("## Replies\n\n" + "\n\n".join(reply_lines))

    return FetchedDoc(
        title=title,
        text="\n\n".join(sections),
        url=_message_deep_link(
            root_message, team_id=team_id, channel_id=channel_id, message_id=message_id
        ),
        external_id=_thread_external_id(team_id, channel_id, message_id),
        modified_at=latest_ts,
        acl=SourceAcl(principals=principals, scope_ids=scope_ids),
        mime_type="text/plain",
    )


@dataclass(frozen=True, eq=False, repr=False)
class MsTeamsConnector:
    """Managed read-only Microsoft Teams connector (ADR-0019, Issue #1149)."""

    name = "msteams"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise Microsoft Teams source config (INV-8)."""
        parsed = _parse_config(config)
        out: dict[str, object] = {
            "team_ids": list(parsed.team_ids),
            "include_private_channels": parsed.include_private_channels,
            "include_files": parsed.include_files,
            "include_replies": parsed.include_replies,
        }
        if parsed.channel_ids is not None:
            out["channel_ids"] = list(parsed.channel_ids)
        return out

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Microsoft Entra ID OAuth 2.0 endpoints + pinned host set (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
            token_url="https://login.microsoftonline.com/common/oauth2/v2.0/token",
            scopes=(
                "Team.ReadBasic.All",
                "Channel.ReadBasic.All",
                "ChannelMessage.Read.All",
                "ChannelMember.Read.All",
                "TeamMember.Read.All",
                "Files.Read.All",
                "User.Read",
                "offline_access",
            ),
            client_id=get_settings().msteams_oauth_client_id,
            client_secret=get_settings().msteams_oauth_client_secret,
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

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed standard vs private/shared channel membership mapper."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe (``GET /v1.0/me``); reports faults, never raises."""
        try:
            email = await api.fetch_me_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of configured teams & channels (ADR-0019 §3).

        Captures Graph channel delta links and membership digests so subsequent
        incremental runs replay only changed/deleted messages and detect
        membership-change cascades.
        """
        from app.core.config import get_settings

        cap = get_settings().msteams_fetch_max_bytes
        cfg = _parse_config(source.config)
        effective_ctx = cls._effective_ctx(run.acl_context)

        baseline_ts = _format_iso_utc(datetime.now(UTC))
        docs: list[FetchedDoc] = []
        skipped = 0
        channel_states: dict[str, dict[str, str | None]] = {}

        for team_id in cfg.team_ids:
            team = await api.get_team(run.http, team_id=team_id)
            team_name = cls._team_display_name(team, team_id)
            team_members = await api.list_team_members(run.http, team_id=team_id)
            channels = cls._filter_channels(
                await api.list_channels(run.http, team_id=team_id), cfg=cfg
            )

            for channel in channels:
                channel_id = channel.get("id")
                if not isinstance(channel_id, str) or not channel_id:
                    skipped += 1
                    continue
                channel_name = cls._channel_display_name(channel, channel_id)
                membership_type = cls._channel_membership_type(channel)

                try:
                    channel_members = await cls._fetch_authoritative_channel_members(
                        run.http,
                        team_id=team_id,
                        channel_id=channel_id,
                        membership_type=membership_type,
                    )
                except _AclUnavailable:
                    skipped += 1
                    continue

                principals = cls.map_acl(
                    {
                        "membership_type": membership_type,
                        "team_members": team_members,
                        "channel_members": channel_members,
                    },
                    effective_ctx,
                )
                scope_ids = frozenset({f"team:{team_id}", _channel_scope_id(team_id, channel_id)})
                membership_hash = _compute_membership_hash(
                    membership_type=membership_type,
                    team_members=team_members,
                    channel_members=channel_members,
                )

                # Drain initial /messages/delta to capture all messages + baseline deltaLink.
                messages, delta_link = await cls._drain_initial_channel_delta(
                    run.http, team_id=team_id, channel_id=channel_id
                )

                channel_high_water = baseline_ts
                for msg in messages:
                    mod = _message_timestamp(msg)
                    if mod is not None:
                        mod_iso = _format_iso_utc(mod)
                        if mod_iso > channel_high_water:
                            channel_high_water = mod_iso
                    if msg.get("replyToId") is not None:
                        continue
                    msg_id = msg.get("id")
                    if not isinstance(msg_id, str) or not msg_id:
                        continue
                    if _is_deleted_message(msg) or _is_system_event(msg):
                        continue
                    replies = (
                        await api.list_message_replies(
                            run.http, team_id=team_id, channel_id=channel_id, message_id=msg_id
                        )
                        if cfg.include_replies
                        else []
                    )
                    thread_doc = _build_thread_doc(
                        msg,
                        replies,
                        team_id=team_id,
                        team_name=team_name,
                        channel_id=channel_id,
                        channel_name=channel_name,
                        membership_type=membership_type,
                        principals=principals,
                        scope_ids=scope_ids,
                    )
                    if thread_doc is not None:
                        docs.append(thread_doc)

                if cfg.include_files:
                    file_docs, file_skipped = await cls._fetch_channel_files(
                        run.http,
                        team_id=team_id,
                        channel=channel,
                        channel_id=channel_id,
                        principals=principals,
                        scope_ids=scope_ids,
                        cap=cap,
                    )
                    docs.extend(file_docs)
                    skipped += file_skipped

                channel_states[_channel_key(team_id, channel_id)] = {
                    "delta_link": delta_link,
                    "last_modified": channel_high_water,
                    "membership_hash": membership_hash,
                }

        return FullSyncResult(
            docs=tuple(docs),
            baseline_cursor=_encode_cursor(cfg.team_ids, channel_states),
            skipped_count=skipped,
        )

    # --- incremental sync ----------------------------------------------------

    @classmethod
    async def fetch_changes(
        cls, source: Source, cursor: str, run: ConnectorRun
    ) -> AsyncIterator[SyncPage]:
        """Incremental Graph channel messages delta replay (ADR-0019 §3).

        Yields one :class:`SyncPage` per delta page so the framework commits
        mutations, ``deleted_external_ids``, ``stale_scope_ids``, and
        ``next_cursor`` atomically. Handles:

        * deleted messages (``@removed`` / ``deletedDateTime``) →
          ``deleted_external_ids``;
        * team or private/shared channel membership changes →
          ``stale_scope_ids`` + budget-bounded thread/file re-examination;
        * membership fetch failure, cascade enumeration failure, budget
          exhaustion, or malformed/unprovable delta items →
          ``PageIntegrity.INCOMPLETE`` (fail closed);
        * invalid/missing/expired (HTTP 410 / ``syncStateNotFound``) cursor →
          :class:`CursorExpiredError` before any page is yielded.
        """
        from app.core.config import get_settings

        cap = get_settings().msteams_fetch_max_bytes
        cfg = _parse_config(source.config)
        effective_ctx = cls._effective_ctx(run.acl_context)
        channel_states = _decode_cursor(cursor, expected_teams=cfg.team_ids)
        refetch_budget = _CASCADE_REFETCH_BUDGET
        yielded_any = False
        pending_removed_scopes: set[str] = set()

        for team_id in cfg.team_ids:
            team = await api.get_team(run.http, team_id=team_id)
            team_name = cls._team_display_name(team, team_id)
            team_members = await api.list_team_members(run.http, team_id=team_id)
            channels = cls._filter_channels(
                await api.list_channels(run.http, team_id=team_id), cfg=cfg
            )

            active_keys = {
                _channel_key(team_id, str(ch["id"]))
                for ch in channels
                if isinstance(ch.get("id"), str) and ch["id"]
            }
            team_prefix = f"{team_id}:"
            for prev_key in list(channel_states):
                if prev_key.startswith(team_prefix) and prev_key not in active_keys:
                    removed_channel_id = prev_key[len(team_prefix) :]
                    pending_removed_scopes.add(_channel_scope_id(team_id, removed_channel_id))
                    del channel_states[prev_key]

            for channel in channels:
                channel_id = channel.get("id")
                if not isinstance(channel_id, str) or not channel_id:
                    continue
                channel_name = cls._channel_display_name(channel, channel_id)
                membership_type = cls._channel_membership_type(channel)
                ch_key = _channel_key(team_id, channel_id)
                ch_scope = _channel_scope_id(team_id, channel_id)
                scope_ids = frozenset({f"team:{team_id}", ch_scope})
                prev_state = channel_states.get(ch_key)
                prev_hash = prev_state.get("membership_hash") if prev_state else None
                prev_delta_link = prev_state.get("delta_link") if prev_state else None
                channel_high_water = (
                    prev_state.get("last_modified") if prev_state else None
                ) or _format_iso_utc(datetime.now(UTC))

                try:
                    channel_members = await cls._fetch_authoritative_channel_members(
                        run.http,
                        team_id=team_id,
                        channel_id=channel_id,
                        membership_type=membership_type,
                    )
                except _AclUnavailable:
                    stale = frozenset({ch_scope} | pending_removed_scopes)
                    pending_removed_scopes.clear()
                    yielded_any = True
                    yield SyncPage(
                        upserts=(),
                        deleted_external_ids=frozenset(),
                        next_cursor=_encode_cursor(cfg.team_ids, channel_states),
                        stale_scope_ids=stale,
                        integrity=PageIntegrity.INCOMPLETE,
                    )
                    continue

                principals = cls.map_acl(
                    {
                        "membership_type": membership_type,
                        "team_members": team_members,
                        "channel_members": channel_members,
                    },
                    effective_ctx,
                )
                current_hash = _compute_membership_hash(
                    membership_type=membership_type,
                    team_members=team_members,
                    channel_members=channel_members,
                )
                membership_changed = prev_hash is not None and prev_hash != current_hash

                emitted_thread_ids: set[str] = set()
                current_delta_url = prev_delta_link

                for _ in range(api._MAX_PAGINATION_PAGES):
                    items, next_link, delta_link = await api.list_channel_messages_delta_page(
                        run.http,
                        team_id=team_id,
                        channel_id=channel_id,
                        delta_url=current_delta_url,
                    )

                    upserts: list[FetchedDoc] = []
                    deleted: set[str] = set()
                    stale_scopes: set[str] = set(pending_removed_scopes)
                    pending_removed_scopes.clear()
                    parent_refreshes: list[str] = []
                    incomplete = False

                    for item in items:
                        msg_id = item.get("id")
                        if not isinstance(msg_id, str) or not msg_id:
                            incomplete = True
                            continue

                        mod_dt = _message_timestamp(item) or _parse_iso_utc(
                            item.get("deletedDateTime")
                        )
                        if mod_dt is not None:
                            mod_iso = _format_iso_utc(mod_dt)
                            if mod_iso > channel_high_water:
                                channel_high_water = mod_iso

                        reply_to_id = item.get("replyToId")
                        if _is_deleted_message(item):
                            if isinstance(reply_to_id, str) and reply_to_id:
                                parent_refreshes.append(reply_to_id)
                            else:
                                deleted.add(_thread_external_id(team_id, channel_id, msg_id))
                            continue

                        if _is_system_event(item):
                            continue

                        # Live change carrying no body/subject/timestamps ⇒ unprovable.
                        if (
                            item.get("body") is None
                            and item.get("subject") is None
                            and item.get("createdDateTime") is None
                            and item.get("lastModifiedDateTime") is None
                        ):
                            incomplete = True
                            continue

                        if isinstance(reply_to_id, str) and reply_to_id:
                            parent_refreshes.append(reply_to_id)
                            continue

                        replies = (
                            await api.list_message_replies(
                                run.http,
                                team_id=team_id,
                                channel_id=channel_id,
                                message_id=msg_id,
                            )
                            if cfg.include_replies
                            else []
                        )
                        doc = _build_thread_doc(
                            item,
                            replies,
                            team_id=team_id,
                            team_name=team_name,
                            channel_id=channel_id,
                            channel_name=channel_name,
                            membership_type=membership_type,
                            principals=principals,
                            scope_ids=scope_ids,
                        )
                        if doc is not None:
                            if doc.external_id is not None:
                                emitted_thread_ids.add(doc.external_id)
                            upserts.append(doc)

                    # Re-fetch parent threads touched by reply additions/edits/deletions.
                    for parent_id in dict.fromkeys(parent_refreshes):
                        ext_id = _thread_external_id(team_id, channel_id, parent_id)
                        if ext_id in emitted_thread_ids or ext_id in deleted:
                            continue
                        parent_msg = await api.get_channel_message(
                            run.http,
                            team_id=team_id,
                            channel_id=channel_id,
                            message_id=parent_id,
                        )
                        if parent_msg is None or _is_deleted_message(parent_msg):
                            deleted.add(ext_id)
                            continue
                        replies = (
                            await api.list_message_replies(
                                run.http,
                                team_id=team_id,
                                channel_id=channel_id,
                                message_id=parent_id,
                            )
                            if cfg.include_replies
                            else []
                        )
                        doc = _build_thread_doc(
                            parent_msg,
                            replies,
                            team_id=team_id,
                            team_name=team_name,
                            channel_id=channel_id,
                            channel_name=channel_name,
                            membership_type=membership_type,
                            principals=principals,
                            scope_ids=scope_ids,
                        )
                        if doc is not None:
                            emitted_thread_ids.add(ext_id)
                            upserts.append(doc)

                    # Terminal page of this channel: process membership-change cascade.
                    if next_link is None and membership_changed:
                        stale_scopes.add(ch_scope)
                        refetched, used, cascade_ok = await cls._refetch_channel_cascade(
                            run.http,
                            cfg=cfg,
                            team_id=team_id,
                            team_name=team_name,
                            channel=channel,
                            channel_id=channel_id,
                            channel_name=channel_name,
                            membership_type=membership_type,
                            principals=principals,
                            scope_ids=scope_ids,
                            cap=cap,
                            already_emitted=emitted_thread_ids,
                            budget=refetch_budget,
                        )
                        refetch_budget -= used
                        upserts.extend(refetched)
                        if not cascade_ok:
                            incomplete = True

                    next_delta = (
                        next_link if next_link is not None else (delta_link or prev_delta_link)
                    )
                    stored_hash = (
                        current_hash
                        if (next_link is None and not incomplete)
                        else (prev_hash or current_hash)
                    )
                    channel_states[ch_key] = {
                        "delta_link": next_delta,
                        "last_modified": channel_high_water,
                        "membership_hash": stored_hash,
                    }
                    yielded_any = True
                    yield SyncPage(
                        upserts=tuple(upserts),
                        deleted_external_ids=frozenset(deleted),
                        next_cursor=_encode_cursor(cfg.team_ids, channel_states),
                        stale_scope_ids=frozenset(stale_scopes),
                        integrity=(
                            PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE
                        ),
                    )

                    if next_link is None:
                        break
                    current_delta_url = next_link
                else:
                    raise ConnectorError(
                        "msteams delta pagination exceeded safety limit",
                        code="msteams_api_error",
                    )

        if not yielded_any:
            yield SyncPage(
                upserts=(),
                deleted_external_ids=frozenset(),
                next_cursor=_encode_cursor(cfg.team_ids, channel_states),
                stale_scope_ids=frozenset(pending_removed_scopes),
                integrity=PageIntegrity.COMPLETE,
            )

    # --- helpers -------------------------------------------------------------

    @staticmethod
    def _effective_ctx(ctx: AclMappingContext | None) -> AclMappingContext:
        if ctx is not None:
            return ctx
        return AclMappingContext(
            email_to_user_id=MappingProxyType({}),
            evaluated_at=datetime.fromtimestamp(0, tz=UTC),
        )

    @staticmethod
    def _team_display_name(team: Mapping[str, Any], team_id: str) -> str:
        name = team.get("displayName")
        return name.strip() if isinstance(name, str) and name.strip() else team_id

    @staticmethod
    def _channel_display_name(channel: Mapping[str, Any], channel_id: str) -> str:
        name = channel.get("displayName")
        return name.strip() if isinstance(name, str) and name.strip() else channel_id

    @staticmethod
    def _channel_membership_type(channel: Mapping[str, Any]) -> str:
        raw = channel.get("membershipType")
        if isinstance(raw, str) and raw in KNOWN_MEMBERSHIP_TYPES:
            return raw
        return str(raw) if isinstance(raw, str) else ""

    @staticmethod
    def _filter_channels(
        channels: list[dict[str, Any]], *, cfg: _MsTeamsConfig
    ) -> list[dict[str, Any]]:
        selected: list[dict[str, Any]] = []
        allow_ids = set(cfg.channel_ids) if cfg.channel_ids is not None else None
        for ch in channels:
            ch_id = ch.get("id")
            if not isinstance(ch_id, str) or not ch_id:
                continue
            if allow_ids is not None and ch_id not in allow_ids:
                continue
            mtype = ch.get("membershipType")
            if not cfg.include_private_channels and mtype in DIRECT_ONLY_MEMBERSHIP_TYPES:
                continue
            selected.append(ch)
        return selected

    @classmethod
    async def _fetch_authoritative_channel_members(
        cls,
        http: httpx.AsyncClient,
        *,
        team_id: str,
        channel_id: str,
        membership_type: str,
    ) -> list[dict[str, Any]]:
        """Fetch direct channel members for private/shared channels (fail closed)."""
        if membership_type not in DIRECT_ONLY_MEMBERSHIP_TYPES:
            return []
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                return await api.list_channel_members(http, team_id=team_id, channel_id=channel_id)
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "msteams.channel_acl_fetch_failed",
                        team_id=team_id,
                        channel_id=channel_id,
                        code=exc.code,
                    )
                    raise _AclUnavailable(channel_id) from exc
        raise _AclUnavailable(channel_id)  # pragma: no cover — loop always returns/raises

    @classmethod
    async def _drain_initial_channel_delta(
        cls,
        http: httpx.AsyncClient,
        *,
        team_id: str,
        channel_id: str,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Drain initial ``/messages/delta`` to collect all messages + baseline deltaLink."""
        messages: list[dict[str, Any]] = []
        next_url: str | None = None
        final_delta: str | None = None
        for _ in range(api._MAX_PAGINATION_PAGES):
            items, next_link, delta_link = await api.list_channel_messages_delta_page(
                http, team_id=team_id, channel_id=channel_id, delta_url=next_url
            )
            messages.extend(items)
            if delta_link is not None:
                final_delta = delta_link
            if next_link is None:
                return messages, final_delta
            next_url = next_link
        raise ConnectorError(
            "msteams initial delta pagination exceeded safety limit",
            code="msteams_api_error",
        )

    @classmethod
    async def _fetch_channel_files(
        cls,
        http: httpx.AsyncClient,
        *,
        team_id: str,
        channel: Mapping[str, Any],
        channel_id: str,
        principals: frozenset[str],
        scope_ids: frozenset[str],
        cap: int,
    ) -> tuple[list[FetchedDoc], int]:
        """Download supported files in a channel's filesFolder under ``cap``."""
        folder = await api.get_channel_files_folder(http, team_id=team_id, channel_id=channel_id)
        if folder is None:
            return [], 0
        parent_ref = folder.get("parentReference")
        drive_id = parent_ref.get("driveId") if isinstance(parent_ref, Mapping) else None
        folder_id = folder.get("id")
        if (
            not isinstance(drive_id, str)
            or not drive_id
            or not isinstance(folder_id, str)
            or not folder_id
        ):
            return [], 0

        children = await api.list_drive_folder_children(http, drive_id=drive_id, item_id=folder_id)
        docs: list[FetchedDoc] = []
        skipped = 0
        for item in children:
            if "folder" in item:
                continue
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id:
                skipped += 1
                continue
            mime, declared_size = _drive_item_mime_and_size(item)
            if mime is None or mime not in _PASSTHROUGH_MIMES:
                get_logger(__name__).info(
                    "msteams.skip_unsupported_file",
                    item_id=item_id,
                    mime=mime,
                )
                skipped += 1
                continue
            if declared_size is not None and declared_size > cap:
                get_logger(__name__).info(
                    "msteams.skip_oversize_file",
                    item_id=item_id,
                    size=declared_size,
                )
                skipped += 1
                continue
            payload = await api.download_drive_item(
                http, drive_id=drive_id, item_id=item_id, max_bytes=cap
            )
            if payload is None:
                get_logger(__name__).info(
                    "msteams.skip_oversize_file",
                    item_id=item_id,
                )
                skipped += 1
                continue
            raw_name = item.get("name")
            title = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else item_id
            docs.append(
                FetchedDoc(
                    title=title,
                    text="",
                    url=_file_deep_link(
                        item,
                        channel=channel,
                        team_id=team_id,
                        channel_id=channel_id,
                        item_id=item_id,
                    ),
                    external_id=_file_external_id(team_id, channel_id, item_id),
                    modified_at=_parse_iso_utc(item.get("lastModifiedDateTime")),
                    acl=SourceAcl(principals=principals, scope_ids=scope_ids),
                    data=payload,
                    mime_type=mime,
                )
            )
        return docs, skipped

    @classmethod
    async def _refetch_channel_cascade(
        cls,
        http: httpx.AsyncClient,
        *,
        cfg: _MsTeamsConfig,
        team_id: str,
        team_name: str,
        channel: Mapping[str, Any],
        channel_id: str,
        channel_name: str,
        membership_type: str,
        principals: frozenset[str],
        scope_ids: frozenset[str],
        cap: int,
        already_emitted: set[str],
        budget: int,
    ) -> tuple[list[FetchedDoc], int, bool]:
        """Re-examine all threads/files in a channel after a membership change."""
        try:
            messages = await api.list_channel_messages(http, team_id=team_id, channel_id=channel_id)
        except ConnectorError:
            return [], 0, False

        docs: list[FetchedDoc] = []
        used = 0
        for msg in messages:
            if msg.get("replyToId") is not None:
                continue
            msg_id = msg.get("id")
            if not isinstance(msg_id, str) or not msg_id:
                continue
            if _is_deleted_message(msg) or _is_system_event(msg):
                continue
            ext_id = _thread_external_id(team_id, channel_id, msg_id)
            if ext_id in already_emitted:
                continue
            if used >= budget:
                return docs, used, False
            used += 1
            try:
                replies = (
                    await api.list_message_replies(
                        http, team_id=team_id, channel_id=channel_id, message_id=msg_id
                    )
                    if cfg.include_replies
                    else []
                )
            except ConnectorError:
                return docs, used, False
            doc = _build_thread_doc(
                msg,
                replies,
                team_id=team_id,
                team_name=team_name,
                channel_id=channel_id,
                channel_name=channel_name,
                membership_type=membership_type,
                principals=principals,
                scope_ids=scope_ids,
            )
            if doc is not None:
                already_emitted.add(ext_id)
                docs.append(doc)

        if cfg.include_files:
            try:
                file_docs, _ = await cls._fetch_channel_files(
                    http,
                    team_id=team_id,
                    channel=channel,
                    channel_id=channel_id,
                    principals=principals,
                    scope_ids=scope_ids,
                    cap=cap,
                )
            except ConnectorError:
                return docs, used, False
            for fdoc in file_docs:
                if used >= budget:
                    return docs, used, False
                used += 1
                docs.append(fdoc)

        return docs, used, True


__all__ = ("MsTeamsConnector", "extract_message_body")
