"""The Asana connector — read-only sync, project ACL mirroring & incremental sync.

Issue #1157, ADR-0019 §2/§3/§5. The single module boundary that talks to Asana
(ADR-0004): plain httpx against Asana REST API v1.0 over the framework's
guarded, authenticated ``run.http`` — no vendor SDK, no vault/DB/config-secret
access from connector code (ADR-0019 §4 prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Asana OAuth 2.0 endpoints (``app.asana.com/-/oauth_authorize``,
  ``app.asana.com/-/oauth_token``) + pinned host set (``app.asana.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe (``GET /users/me``);
* ``sync(source, run)`` — full read-only enumeration of workspace projects,
  tasks, comments/stories, and attachments; baseline ``/events`` sync tokens
  captured **before** task enumeration begins;
* ``fetch_changes(source, cursor, run)`` — incremental replay via Asana
  ``/events`` sync tokens (HTTP 412 → :class:`CursorExpiredError`) with
  ``modified_since`` fallback, deleted-task reconciliation, project ACL change
  cascades (``stale_scope_ids`` + budget-bounded task re-examination), and
  fail-closed ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed project visibility/membership +
  optional task follower intersection (:mod:`app.connectors.asana.acl`).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.asana import api
from app.connectors.asana.acl import map_acl as _map_acl_impl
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
from app.core.logging import get_logger
from app.domain.entities import Source

# Validation pattern for Asana GIDs (prevents path traversal & query injection).
_GID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Whitespace normalization for extracted HTML notes.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Supported attachment file extensions → MIME types for binary passthrough.
_EXTENSION_MIMES = MappingProxyType(
    {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".markdown": "text/markdown",
    }
)

_PASSTHROUGH_MIMES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "text/plain",
        "text/markdown",
    }
)

# Tags whose contents are never readable prose in Asana html_notes.
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_BLOCK_TAGS = frozenset(
    {"body", "p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "blockquote"}
)

# Bounded ACL-fetch retries per project (ADR-0019 §2 fail closed).
_ACL_FETCH_ATTEMPTS = 2

# Cascade re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Upper bound on event pages per project per incremental run.
_MAX_EVENT_PAGES = 100

# Cursor schema version.
_CURSOR_VERSION = 1

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "workspace_gid",
        "project_gids",
        "include_comments",
        "include_attachments",
        "include_completed",
        "collection_id",
    }
)

# Event actions treated as deletions/removals.
_DELETE_ACTIONS = frozenset({"deleted", "removed"})

# Event actions treated as live task mutations.
_UPSERT_ACTIONS = frozenset({"added", "changed", "undeleted"})

# Container resource types whose events trigger a project ACL cascade.
_CASCADE_RESOURCE_TYPES = frozenset({"project", "project_membership", "membership"})


class _AclUnavailable(Exception):
    """Project memberships could not be fetched (fail closed per ADR-0019 §2)."""


@dataclass(frozen=True, slots=True)
class _AsanaConfig:
    """Validated Asana source configuration."""

    workspace_gid: str
    project_gids: tuple[str, ...] | None
    include_comments: bool
    include_attachments: bool
    include_completed: bool


class _HtmlNotesExtractor(HTMLParser):
    """Extract clean plain text from Asana ``html_notes`` (call-local, P3 safe)."""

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
        if lower == "li":
            self._parts.append("\n- ")
        elif lower in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if lower in _BLOCK_TAGS:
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


def extract_html_notes(html_notes: str) -> str:
    """Convert Asana XML/HTML notes into clean readable plain text."""
    if not html_notes:
        return ""
    parser = _HtmlNotesExtractor()
    parser.feed(html_notes)
    parser.close()
    return _normalize_ws(parser.text())


def _parse_config(config: Mapping[str, object]) -> _AsanaConfig:
    """Validate and parse Asana connector config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown asana config keys: {', '.join(unknown)}")

    workspace_gid = config.get("workspace_gid")
    if not isinstance(workspace_gid, str) or not _GID_RE.match(workspace_gid):
        raise ConnectorConfigError(
            "workspace_gid must be a non-empty alphanumeric/hyphen/underscore GID"
        )

    raw_projects = config.get("project_gids")
    project_gids: tuple[str, ...] | None = None
    if raw_projects is not None:
        if not isinstance(raw_projects, list) or not raw_projects:
            raise ConnectorConfigError("project_gids must be a non-empty list of project GIDs")
        seen: set[str] = set()
        normalized: list[str] = []
        for item in raw_projects:
            if not isinstance(item, str):
                raise ConnectorConfigError("each project_gids entry must be a string")
            gid = item.strip()
            if not _GID_RE.match(gid):
                raise ConnectorConfigError(f"invalid asana project GID {item!r}")
            if gid not in seen:
                seen.add(gid)
                normalized.append(gid)
        project_gids = tuple(normalized)

    include_comments = config.get("include_comments", True)
    if not isinstance(include_comments, bool):
        raise ConnectorConfigError("include_comments must be a boolean")

    include_attachments = config.get("include_attachments", True)
    if not isinstance(include_attachments, bool):
        raise ConnectorConfigError("include_attachments must be a boolean")

    include_completed = config.get("include_completed", True)
    if not isinstance(include_completed, bool):
        raise ConnectorConfigError("include_completed must be a boolean")

    return _AsanaConfig(
        workspace_gid=workspace_gid,
        project_gids=project_gids,
        include_comments=include_comments,
        include_attachments=include_attachments,
        include_completed=include_completed,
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


def _hash_acl(raw_acl: Mapping[str, object]) -> str:
    """Deterministic fingerprint of a project's raw ACL payload for cascade detection."""
    canonical = json.dumps(raw_acl, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def _encode_cursor(
    *,
    workspace_gid: str,
    projects: Mapping[str, Mapping[str, object]],
    since: str,
    mode: str = "events",
) -> str:
    ordered: dict[str, dict[str, object]] = {}
    for gid in sorted(projects):
        state = projects[gid]
        task_gids_raw = state.get("task_gids")
        task_gids = (
            sorted({str(t) for t in task_gids_raw if isinstance(t, str) and t})
            if isinstance(task_gids_raw, list | tuple | set | frozenset)
            else []
        )
        entry: dict[str, object] = {
            "sync_token": state.get("sync_token"),
            "acl_hash": state.get("acl_hash", ""),
            "task_gids": task_gids,
            "modified_since": state.get("modified_since", since),
        }
        ordered[gid] = entry
    return json.dumps(
        {
            "v": _CURSOR_VERSION,
            "workspace_gid": workspace_gid,
            "mode": mode,
            "since": since,
            "projects": ordered,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(
    cursor: str,
    *,
    workspace_gid: str,
    expected_project_gids: tuple[str, ...] | None,
) -> tuple[str, str, dict[str, dict[str, Any]]]:
    """Decode and validate an Asana cursor; raises CursorExpiredError on mismatch."""
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("asana cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("asana cursor version mismatch")
    if parsed.get("workspace_gid") != workspace_gid:
        raise CursorExpiredError("asana cursor workspace mismatch")

    mode = parsed.get("mode", "events")
    if mode not in {"events", "modified_since"}:
        raise CursorExpiredError("asana cursor has unsupported mode")

    since = parsed.get("since")
    if not isinstance(since, str) or _parse_iso_utc(since) is None:
        raise CursorExpiredError("asana cursor missing valid since timestamp")

    raw_projects = parsed.get("projects")
    if not isinstance(raw_projects, dict) or not raw_projects:
        raise CursorExpiredError("asana cursor missing project state")

    target_gids = (
        list(expected_project_gids)
        if expected_project_gids is not None
        else sorted(k for k in raw_projects if isinstance(k, str) and _GID_RE.match(k))
    )
    if not target_gids:
        raise CursorExpiredError("asana cursor contains no valid project GIDs")

    projects: dict[str, dict[str, Any]] = {}
    for gid in target_gids:
        state = raw_projects.get(gid)
        if not isinstance(state, dict):
            raise CursorExpiredError(f"asana cursor missing state for project {gid!r}")
        sync_token = state.get("sync_token")
        if sync_token is not None and (not isinstance(sync_token, str) or not sync_token):
            raise CursorExpiredError(f"asana cursor has invalid sync_token for project {gid!r}")
        mod_since = state.get("modified_since", since)
        if not isinstance(mod_since, str) or _parse_iso_utc(mod_since) is None:
            raise CursorExpiredError(f"asana cursor has invalid modified_since for project {gid!r}")
        raw_tasks = state.get("task_gids", [])
        if not isinstance(raw_tasks, list):
            raise CursorExpiredError(f"asana cursor has invalid task_gids for project {gid!r}")
        task_gids = sorted({t for t in raw_tasks if isinstance(t, str) and t})
        acl_hash = state.get("acl_hash", "")
        if not isinstance(acl_hash, str):
            raise CursorExpiredError(f"asana cursor has invalid acl_hash for project {gid!r}")
        projects[gid] = {
            "sync_token": sync_token,
            "acl_hash": acl_hash,
            "task_gids": task_gids,
            "modified_since": mod_since,
        }
    return mode, since, projects


def _build_project_acl_raw(
    project: Mapping[str, Any],
    memberships: list[dict[str, Any]],
) -> dict[str, object]:
    """Normalize Asana project visibility + memberships into ``acl.map_acl`` shape."""
    raw: dict[str, object] = {}

    privacy_setting = project.get("privacy_setting")
    if isinstance(privacy_setting, str) and privacy_setting:
        raw["privacy_setting"] = privacy_setting

    public_flag = project.get("public")
    if isinstance(public_flag, bool):
        raw["public"] = public_flag

    # Derive whether this project is workspace-public (non-contradictory).
    is_workspace_public = False
    if privacy_setting == "public_to_workspace" and public_flag is not False:
        is_workspace_public = True
    elif privacy_setting is None and public_flag is True:
        is_workspace_public = True

    permissions: list[dict[str, object]] = []
    if is_workspace_public:
        permissions.append({"type": "anyone", "role": "viewer", "inherited": False})

    for entry in memberships:
        if not isinstance(entry, Mapping):
            continue
        member = entry.get("member")
        if not isinstance(member, Mapping):
            member = entry.get("user")
        if not isinstance(member, Mapping):
            continue

        role_raw = entry.get("access_level") or entry.get("write_access") or "member"
        role = role_raw if isinstance(role_raw, str) else ""

        member_type = member.get("resource_type")
        perm: dict[str, object]
        if member_type == "team":
            perm = {
                "type": "team",
                "role": role,
                "name": member.get("name"),
                "inherited": False,
            }
        elif member_type in {None, "user"}:
            perm = {
                "type": "user",
                "role": role,
                "email": member.get("email"),
                "inherited": False,
            }
        else:
            perm = {
                "type": str(member_type),
                "role": role,
                "inherited": False,
            }

        for flag in ("deleted", "revoked", "expirationTime", "expires_at", "view"):
            if flag in entry:
                perm[flag] = entry[flag]
            elif flag in member:
                perm[flag] = member[flag]

        permissions.append(perm)

    raw["permissions"] = permissions
    return raw


def _build_task_acl_raw(
    project_acl_raw: Mapping[str, object],
    task: Mapping[str, Any],
) -> dict[str, object]:
    """Attach task-level follower restrictions when the task restricts visibility."""
    out: dict[str, object] = dict(project_acl_raw)
    if task.get("restrict_to_followers") is True:
        out["restrict_to_followers"] = True
        raw_followers = task.get("followers")
        if not isinstance(raw_followers, list):
            out["task_followers"] = None
            return out
        follower_entries: list[dict[str, object]] = []
        for follower in raw_followers:
            if not isinstance(follower, Mapping):
                continue
            entry: dict[str, object] = {
                "type": "user",
                "role": "viewer",
                "email": follower.get("email"),
            }
            for flag in ("deleted", "revoked", "expirationTime", "expires_at", "view"):
                if flag in follower:
                    entry[flag] = follower[flag]
            follower_entries.append(entry)
        out["task_followers"] = follower_entries
    return out


def _project_deep_link(project: Mapping[str, Any], *, project_gid: str) -> str:
    permalink = project.get("permalink_url")
    if isinstance(permalink, str) and api.is_pinned_asana_url(permalink):
        return permalink
    return f"https://{api.ASANA_HOST}/0/{quote(project_gid, safe='')}/list"


def _task_deep_link(task: Mapping[str, Any], *, project_gid: str, task_gid: str) -> str:
    permalink = task.get("permalink_url")
    if isinstance(permalink, str) and api.is_pinned_asana_url(permalink):
        return permalink
    return (
        f"https://{api.ASANA_HOST}/0/{quote(project_gid, safe='')}" f"/{quote(task_gid, safe='')}/f"
    )


def _attachment_deep_link(
    attachment: Mapping[str, Any], *, task_url: str, attachment_gid: str
) -> str:
    for key in ("view_url", "permanent_url"):
        candidate = attachment.get(key)
        if isinstance(candidate, str) and candidate.startswith("https://"):
            return candidate
    return f"{task_url}#attachment-{quote(attachment_gid, safe='')}"


def _resolve_attachment_mime(attachment: Mapping[str, Any]) -> str | None:
    raw_mime = attachment.get("mime_type")
    if isinstance(raw_mime, str) and raw_mime:
        cleaned = raw_mime.split(";", 1)[0].strip().lower()
        if cleaned in _PASSTHROUGH_MIMES:
            return cleaned
    name = attachment.get("name")
    if isinstance(name, str) and name:
        suffix = PurePosixPath(name).suffix.lower()
        return _EXTENSION_MIMES.get(suffix)
    return None


def _extract_task_section(task: Mapping[str, Any], *, project_gid: str) -> str | None:
    memberships = task.get("memberships")
    if not isinstance(memberships, list):
        return None
    for entry in memberships:
        if not isinstance(entry, Mapping):
            continue
        proj = entry.get("project")
        if isinstance(proj, Mapping) and proj.get("gid") not in {None, project_gid}:
            continue
        section = entry.get("section")
        if isinstance(section, Mapping):
            name = section.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
    return None


def _format_project_text(project: Mapping[str, Any], *, workspace_name: str) -> str:
    name = str(project.get("name") or project.get("gid") or "Asana Project")
    lines: list[str] = [f"# {name}"]
    meta: list[str] = [f"Workspace: {workspace_name}"]
    team = project.get("team")
    if isinstance(team, Mapping) and isinstance(team.get("name"), str) and team["name"]:
        meta.append(f"Team: {team['name']}")
    privacy = project.get("privacy_setting")
    if isinstance(privacy, str) and privacy:
        meta.append(f"Visibility: {privacy}")
    owner = project.get("owner")
    if isinstance(owner, Mapping) and isinstance(owner.get("name"), str) and owner["name"]:
        meta.append(f"Owner: {owner['name']}")
    lines.append(" | ".join(meta))

    notes = project.get("notes")
    if isinstance(notes, str) and notes.strip():
        lines.append("")
        lines.append(notes.strip())
    return "\n".join(lines).strip()


def _format_task_text(
    task: Mapping[str, Any],
    *,
    workspace_name: str,
    project_name: str,
    project_gid: str,
    stories: list[dict[str, Any]],
    attachments: list[dict[str, Any]],
) -> str:
    name = str(task.get("name") or task.get("gid") or "Untitled Task")
    lines: list[str] = [f"# {name}"]

    meta: list[str] = [f"Workspace: {workspace_name}", f"Project: {project_name}"]
    section = _extract_task_section(task, project_gid=project_gid)
    if section:
        meta.append(f"Section: {section}")
    completed = task.get("completed")
    meta.append("Status: Completed" if completed is True else "Status: Open")

    assignee = task.get("assignee")
    if isinstance(assignee, Mapping):
        assignee_label = assignee.get("name") or assignee.get("email")
        if isinstance(assignee_label, str) and assignee_label:
            meta.append(f"Assignee: {assignee_label}")

    due = task.get("due_at") or task.get("due_on")
    if isinstance(due, str) and due:
        meta.append(f"Due: {due}")

    tags = task.get("tags")
    if isinstance(tags, list):
        tag_names = [
            str(t["name"]).strip()
            for t in tags
            if isinstance(t, Mapping) and isinstance(t.get("name"), str) and t["name"].strip()
        ]
        if tag_names:
            meta.append(f"Tags: {', '.join(tag_names)}")

    lines.append(" | ".join(meta))

    custom_fields = task.get("custom_fields")
    if isinstance(custom_fields, list):
        cf_lines: list[str] = []
        for field_entry in custom_fields:
            if not isinstance(field_entry, Mapping):
                continue
            cf_name = field_entry.get("name")
            cf_val = field_entry.get("display_value")
            if isinstance(cf_name, str) and cf_name and isinstance(cf_val, str) and cf_val.strip():
                cf_lines.append(f"- {cf_name}: {cf_val.strip()}")
        if cf_lines:
            lines.append("")
            lines.append("## Custom Fields")
            lines.extend(cf_lines)

    notes = task.get("notes")
    body_text = notes.strip() if isinstance(notes, str) and notes.strip() else ""
    if not body_text:
        html_notes = task.get("html_notes")
        if isinstance(html_notes, str) and html_notes.strip():
            body_text = extract_html_notes(html_notes)
    if body_text:
        lines.append("")
        lines.append(body_text)

    comment_lines: list[str] = []
    for story in stories:
        if not isinstance(story, Mapping):
            continue
        subtype = story.get("resource_subtype")
        story_type = story.get("type")
        if subtype != "comment_added" and story_type != "comment":
            continue
        text = story.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        author = story.get("created_by")
        author_label = "Unknown"
        if isinstance(author, Mapping):
            candidate = author.get("name") or author.get("email")
            if isinstance(candidate, str) and candidate:
                author_label = candidate
        created_at = story.get("created_at")
        stamp = f" ({created_at})" if isinstance(created_at, str) and created_at else ""
        comment_lines.append(f"- {author_label}{stamp}: {text.strip()}")

    if comment_lines:
        lines.append("")
        lines.append("## Comments")
        lines.extend(comment_lines)

    attachment_lines: list[str] = []
    for att in attachments:
        if not isinstance(att, Mapping):
            continue
        att_name = att.get("name")
        if not isinstance(att_name, str) or not att_name.strip():
            continue
        att_url = att.get("view_url") or att.get("permanent_url")
        if isinstance(att_url, str) and att_url.startswith("https://"):
            attachment_lines.append(f"- {att_name.strip()} ({att_url})")
        else:
            attachment_lines.append(f"- {att_name.strip()}")

    if attachment_lines:
        lines.append("")
        lines.append("## Attachments")
        lines.extend(attachment_lines)

    return "\n".join(lines).strip()


@dataclass(frozen=True, eq=False, repr=False)
class AsanaConnector:
    """Managed read-only Asana connector (ADR-0019, Issue #1157)."""

    name = "asana"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise Asana source config (INV-8)."""
        parsed = _parse_config(config)
        out: dict[str, object] = {
            "workspace_gid": parsed.workspace_gid,
            "include_comments": parsed.include_comments,
            "include_attachments": parsed.include_attachments,
            "include_completed": parsed.include_completed,
        }
        if parsed.project_gids is not None:
            out["project_gids"] = list(parsed.project_gids)
        return out

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Asana OAuth 2.0 endpoints + pinned host set (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://app.asana.com/-/oauth_authorize",
            token_url="https://app.asana.com/-/oauth_token",
            scopes=(
                "workspaces:read",
                "projects:read",
                "tasks:read",
                "stories:read",
                "attachments:read",
                "users:read",
            ),
            client_id=get_settings().asana_oauth_client_id,
            client_secret=get_settings().asana_oauth_client_secret,
            allowed_hosts=(api.ASANA_HOST,),
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange Asana identity probe (``GET /users/me``)."""
        return await api.fetch_me_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed project visibility/membership + follower intersection."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe (``GET /users/me``); reports faults, never raises."""
        try:
            email = await api.fetch_me_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of workspace projects, tasks, stories & attachments.

        Captures each project's ``/events`` sync token **before** enumerating its
        tasks so nothing changing mid-enumeration is lost (ADR-0019 §3).
        """
        from app.core.config import get_settings

        cap = get_settings().asana_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = run.acl_context

        workspace = await api.get_workspace(run.http, cfg.workspace_gid)
        workspace_name = str(workspace.get("name") or cfg.workspace_gid)

        projects = await cls._resolve_projects(run.http, cfg=cfg)
        baseline_ts = _format_iso_utc(datetime.now(UTC))

        docs: list[FetchedDoc] = []
        skipped = 0
        cursor_projects: dict[str, dict[str, object]] = {}

        for project in projects:
            project_gid = project.get("gid")
            if not isinstance(project_gid, str) or not project_gid:
                skipped += 1
                continue

            # 1. Capture /events sync token BEFORE enumerating tasks.
            sync_token = await api.get_initial_sync_token(run.http, project_gid)

            # 2. Fetch authoritative project memberships (fail closed on error).
            try:
                memberships = await cls._fetch_project_memberships(run.http, project_gid)
            except _AclUnavailable:
                skipped += 1
                continue

            project_acl_raw = _build_project_acl_raw(project, memberships)
            acl_hash = _hash_acl(project_acl_raw)
            project_principals = (
                cls.map_acl(project_acl_raw, ctx) if ctx is not None else frozenset()
            )
            project_scope = frozenset({f"workspace:{cfg.workspace_gid}", f"project:{project_gid}"})

            # 3. Emit project overview document.
            docs.append(
                cls._build_project_doc(
                    project,
                    project_gid=project_gid,
                    workspace_name=workspace_name,
                    acl=SourceAcl(principals=project_principals, scope_ids=project_scope),
                )
            )

            # 4. Enumerate tasks, stories, and attachments.
            tasks = await api.list_project_tasks(run.http, project_gid)
            known_task_gids: list[str] = []
            for task in tasks:
                task_gid = task.get("gid")
                if not isinstance(task_gid, str) or not task_gid:
                    skipped += 1
                    continue
                if not cfg.include_completed and task.get("completed") is True:
                    continue
                task_docs, task_skipped = await cls._build_task_docs(
                    run.http,
                    task,
                    cfg=cfg,
                    workspace_name=workspace_name,
                    project=project,
                    project_gid=project_gid,
                    project_acl_raw=project_acl_raw,
                    ctx=ctx,
                    cap=cap,
                )
                docs.extend(task_docs)
                skipped += task_skipped
                known_task_gids.append(task_gid)

            cursor_projects[project_gid] = {
                "sync_token": sync_token,
                "acl_hash": acl_hash,
                "task_gids": known_task_gids,
                "modified_since": baseline_ts,
            }

        baseline_cursor = (
            _encode_cursor(
                workspace_gid=cfg.workspace_gid,
                projects=cursor_projects,
                since=baseline_ts,
                mode="events",
            )
            if cursor_projects
            else None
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
        """Incremental replay via Asana ``/events`` sync tokens or ``modified_since``.

        Yields atomic :class:`SyncPage` batches per project/page:

        * HTTP 412 from ``/events`` → :class:`CursorExpiredError` before any page
          is yielded on an expired cursor;
        * Deleted/removed tasks (from events, HTTP 404 on refetch, or live-GID
          reconciliation in ``modified_since`` mode) → ``deleted_external_ids``;
        * Project privacy/membership change (event or ``acl_hash`` drift) →
          ``stale_scope_ids`` with ``project:{gid}`` + budget-bounded task
          re-examination;
        * Enumeration failure, budget exhaustion, malformed event, or unreadable
          memberships → ``PageIntegrity.INCOMPLETE`` (fail closed, ADR-0019 §3).
        """
        from app.core.config import get_settings

        cap = get_settings().asana_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = run.acl_context
        mode, since, cursor_projects = _decode_cursor(
            cursor,
            workspace_gid=cfg.workspace_gid,
            expected_project_gids=cfg.project_gids,
        )
        refetch_budget = _CASCADE_REFETCH_BUDGET
        workspace_name = cfg.workspace_gid

        for project_gid in sorted(cursor_projects):
            proj_state = cursor_projects[project_gid]
            use_events = mode == "events" and isinstance(proj_state.get("sync_token"), str)

            if use_events:
                async for page, used in cls._replay_project_events(
                    run.http,
                    cfg=cfg,
                    workspace_name=workspace_name,
                    project_gid=project_gid,
                    cursor_projects=cursor_projects,
                    since=since,
                    ctx=ctx,
                    cap=cap,
                    budget=refetch_budget,
                ):
                    refetch_budget -= used
                    yield page
            else:
                page, used = await cls._replay_project_modified_since(
                    run.http,
                    cfg=cfg,
                    workspace_name=workspace_name,
                    project_gid=project_gid,
                    cursor_projects=cursor_projects,
                    since=since,
                    ctx=ctx,
                    cap=cap,
                    budget=refetch_budget,
                )
                refetch_budget -= used
                yield page

    # --- incremental helpers -------------------------------------------------

    @classmethod
    async def _replay_project_events(
        cls,
        http: httpx.AsyncClient,
        *,
        cfg: _AsanaConfig,
        workspace_name: str,
        project_gid: str,
        cursor_projects: dict[str, dict[str, Any]],
        since: str,
        ctx: AclMappingContext | None,
        cap: int,
        budget: int,
    ) -> AsyncIterator[tuple[SyncPage, int]]:
        """Drain Asana ``/events`` pages for one project, yielding ``(SyncPage, budget_used)``."""
        proj_state = cursor_projects[project_gid]
        token = str(proj_state["sync_token"])
        known_gids: set[str] = set(proj_state["task_gids"])
        prev_acl_hash = str(proj_state["acl_hash"])
        remaining_budget = budget

        # First call /events BEFORE fetching project/memberships so an expired
        # sync token (HTTP 412) raises CursorExpiredError immediately before any
        # page or unnecessary side requests.
        project: dict[str, Any] | None = None
        project_acl_raw: dict[str, object] | None = None
        live_acl_hash: str | None = None
        acl_error = False

        for page_index in range(_MAX_EVENT_PAGES):
            payload = await api.get_events(http, project_gid, sync_token=token)
            next_token = str(payload["sync"])
            raw_events = payload.get("data")
            events = raw_events if isinstance(raw_events, list) else []

            upserts: list[FetchedDoc] = []
            upserted_ids: set[str] = set()
            deleted: set[str] = set()
            stale_scopes: set[str] = set()
            tasks_to_refetch: set[str] = set()
            cascade_triggered = False
            incomplete = False
            used_this_page = 0

            # Load live project + memberships once per project replay.
            if page_index == 0:
                project = await api.get_project_or_none(http, project_gid)
                if project is None or project.get("archived") is True:
                    deleted.add(f"project:{project_gid}")
                    for old_gid in known_gids:
                        deleted.add(f"task:{old_gid}")
                    stale_scopes.add(f"project:{project_gid}")
                    known_gids.clear()
                    proj_state["sync_token"] = next_token
                    proj_state["task_gids"] = []
                    yield (
                        SyncPage(
                            upserts=(),
                            deleted_external_ids=frozenset(deleted),
                            next_cursor=_encode_cursor(
                                workspace_gid=cfg.workspace_gid,
                                projects=cursor_projects,
                                since=since,
                                mode="events",
                            ),
                            stale_scope_ids=frozenset(stale_scopes),
                            integrity=PageIntegrity.COMPLETE,
                        ),
                        0,
                    )
                    return

                ws = project.get("workspace")
                if isinstance(ws, Mapping) and isinstance(ws.get("name"), str) and ws["name"]:
                    workspace_name = ws["name"]
                try:
                    memberships = await cls._fetch_project_memberships(http, project_gid)
                except _AclUnavailable:
                    acl_error = True
                    incomplete = True
                else:
                    project_acl_raw = _build_project_acl_raw(project, memberships)
                    live_acl_hash = _hash_acl(project_acl_raw)
                    if prev_acl_hash and live_acl_hash != prev_acl_hash:
                        cascade_triggered = True
                        stale_scopes.add(f"project:{project_gid}")

            if acl_error or project is None or project_acl_raw is None:
                incomplete = True
            else:
                for event in events:
                    if not isinstance(event, Mapping):
                        incomplete = True
                        continue
                    action = event.get("action")
                    resource = event.get("resource")
                    parent = event.get("parent")
                    if not isinstance(resource, Mapping) or not isinstance(action, str):
                        incomplete = True
                        continue
                    res_gid = resource.get("gid")
                    res_type = resource.get("resource_type") or event.get("type")
                    if not isinstance(res_gid, str) or not res_gid or not isinstance(res_type, str):
                        incomplete = True
                        continue

                    if res_type in _CASCADE_RESOURCE_TYPES:
                        cascade_triggered = True
                        stale_scopes.add(f"project:{project_gid}")
                        continue

                    if res_type == "task":
                        if action in _DELETE_ACTIONS:
                            deleted.add(f"task:{res_gid}")
                            stale_scopes.add(f"task:{res_gid}")
                            known_gids.discard(res_gid)
                        elif action in _UPSERT_ACTIONS:
                            tasks_to_refetch.add(res_gid)
                        else:
                            incomplete = True
                        continue

                    if res_type == "story":
                        parent_gid = (
                            parent.get("gid")
                            if isinstance(parent, Mapping) and parent.get("resource_type") == "task"
                            else None
                        )
                        if isinstance(parent_gid, str) and parent_gid:
                            tasks_to_refetch.add(parent_gid)
                        else:
                            incomplete = True
                        continue

                    if res_type == "attachment":
                        if action in _DELETE_ACTIONS:
                            deleted.add(f"attachment:{res_gid}")
                        parent_gid = (
                            parent.get("gid")
                            if isinstance(parent, Mapping) and parent.get("resource_type") == "task"
                            else None
                        )
                        if isinstance(parent_gid, str) and parent_gid:
                            tasks_to_refetch.add(parent_gid)
                        elif action not in _DELETE_ACTIONS:
                            incomplete = True
                        continue

                    # Unknown resource type we cannot prove safe ⇒ fail closed.
                    incomplete = True

                # Process direct task upserts.
                for task_gid in sorted(tasks_to_refetch):
                    task = await api.get_task_or_none(http, task_gid)
                    if task is None:
                        deleted.add(f"task:{task_gid}")
                        stale_scopes.add(f"task:{task_gid}")
                        known_gids.discard(task_gid)
                        continue
                    if not cfg.include_completed and task.get("completed") is True:
                        deleted.add(f"task:{task_gid}")
                        known_gids.discard(task_gid)
                        continue
                    task_docs, _ = await cls._build_task_docs(
                        http,
                        task,
                        cfg=cfg,
                        workspace_name=workspace_name,
                        project=project,
                        project_gid=project_gid,
                        project_acl_raw=project_acl_raw,
                        ctx=ctx,
                        cap=cap,
                    )
                    for doc in task_docs:
                        if doc.external_id is not None:
                            upserted_ids.add(doc.external_id)
                        upserts.append(doc)
                    known_gids.add(task_gid)

                # Process container cascade (project membership/privacy change).
                if cascade_triggered:
                    (
                        cascade_docs,
                        cascade_deleted,
                        live_gids,
                        cascade_used,
                        cascade_complete,
                    ) = await cls._run_project_cascade(
                        http,
                        cfg=cfg,
                        workspace_name=workspace_name,
                        project=project,
                        project_gid=project_gid,
                        project_acl_raw=project_acl_raw,
                        known_gids=known_gids,
                        already_emitted=upserted_ids,
                        ctx=ctx,
                        cap=cap,
                        budget=remaining_budget,
                    )
                    upserts.extend(cascade_docs)
                    deleted.update(cascade_deleted)
                    used_this_page += cascade_used
                    remaining_budget -= cascade_used
                    if live_gids is not None:
                        known_gids = live_gids
                    if not cascade_complete:
                        incomplete = True

            proj_state["sync_token"] = next_token
            proj_state["task_gids"] = sorted(known_gids)
            if live_acl_hash is not None and not incomplete:
                proj_state["acl_hash"] = live_acl_hash
                prev_acl_hash = live_acl_hash

            next_cursor = _encode_cursor(
                workspace_gid=cfg.workspace_gid,
                projects=cursor_projects,
                since=since,
                mode="events",
            )
            yield (
                SyncPage(
                    upserts=tuple(upserts),
                    deleted_external_ids=frozenset(deleted),
                    next_cursor=next_cursor,
                    stale_scope_ids=frozenset(stale_scopes),
                    integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
                ),
                used_this_page,
            )

            token = next_token
            if payload.get("has_more") is not True:
                return

        raise ConnectorError(
            "asana events pagination exceeded safety limit",
            code="asana_api_error",
        )

    @classmethod
    async def _replay_project_modified_since(
        cls,
        http: httpx.AsyncClient,
        *,
        cfg: _AsanaConfig,
        workspace_name: str,
        project_gid: str,
        cursor_projects: dict[str, dict[str, Any]],
        since: str,
        ctx: AclMappingContext | None,
        cap: int,
        budget: int,
    ) -> tuple[SyncPage, int]:
        """Fallback incremental sync using ``modified_since`` + deleted-task reconciliation."""
        proj_state = cursor_projects[project_gid]
        mod_since = str(proj_state["modified_since"])
        known_gids: set[str] = set(proj_state["task_gids"])
        prev_acl_hash = str(proj_state["acl_hash"])

        upserts: list[FetchedDoc] = []
        upserted_ids: set[str] = set()
        deleted: set[str] = set()
        stale_scopes: set[str] = set()
        incomplete = False
        used = 0
        high_water = mod_since

        project = await api.get_project_or_none(http, project_gid)
        if project is None or project.get("archived") is True:
            deleted.add(f"project:{project_gid}")
            for old_gid in known_gids:
                deleted.add(f"task:{old_gid}")
            stale_scopes.add(f"project:{project_gid}")
            proj_state["task_gids"] = []
            return (
                SyncPage(
                    upserts=(),
                    deleted_external_ids=frozenset(deleted),
                    next_cursor=_encode_cursor(
                        workspace_gid=cfg.workspace_gid,
                        projects=cursor_projects,
                        since=since,
                        mode="modified_since",
                    ),
                    stale_scope_ids=frozenset(stale_scopes),
                    integrity=PageIntegrity.COMPLETE,
                ),
                0,
            )

        ws = project.get("workspace")
        if isinstance(ws, Mapping) and isinstance(ws.get("name"), str) and ws["name"]:
            workspace_name = ws["name"]

        try:
            memberships = await cls._fetch_project_memberships(http, project_gid)
        except _AclUnavailable:
            return (
                SyncPage(
                    upserts=(),
                    deleted_external_ids=frozenset(),
                    next_cursor=_encode_cursor(
                        workspace_gid=cfg.workspace_gid,
                        projects=cursor_projects,
                        since=since,
                        mode="modified_since",
                    ),
                    stale_scope_ids=frozenset({f"project:{project_gid}"}),
                    integrity=PageIntegrity.INCOMPLETE,
                ),
                0,
            )

        project_acl_raw = _build_project_acl_raw(project, memberships)
        live_acl_hash = _hash_acl(project_acl_raw)

        # Fetch tasks modified since the watermark.
        modified_tasks = await api.list_project_tasks(http, project_gid, modified_since=mod_since)
        for task in modified_tasks:
            task_gid = task.get("gid")
            if not isinstance(task_gid, str) or not task_gid:
                incomplete = True
                continue
            mod_dt = _parse_iso_utc(task.get("modified_at"))
            if mod_dt is not None:
                mod_iso = _format_iso_utc(mod_dt)
                if mod_iso > high_water:
                    high_water = mod_iso
            if not cfg.include_completed and task.get("completed") is True:
                deleted.add(f"task:{task_gid}")
                known_gids.discard(task_gid)
                continue
            task_docs, _ = await cls._build_task_docs(
                http,
                task,
                cfg=cfg,
                workspace_name=workspace_name,
                project=project,
                project_gid=project_gid,
                project_acl_raw=project_acl_raw,
                ctx=ctx,
                cap=cap,
            )
            for doc in task_docs:
                if doc.external_id is not None:
                    upserted_ids.add(doc.external_id)
                upserts.append(doc)
            known_gids.add(task_gid)

        # Reconcile deleted tasks via lightweight GID listing.
        live_gid_list = await api.list_project_task_gids(http, project_gid)
        live_gid_set = set(live_gid_list)
        for removed_gid in sorted(known_gids - live_gid_set):
            deleted.add(f"task:{removed_gid}")
            stale_scopes.add(f"task:{removed_gid}")
        known_gids = live_gid_set

        # Project ACL change cascade check.
        if prev_acl_hash and live_acl_hash != prev_acl_hash:
            stale_scopes.add(f"project:{project_gid}")
            (
                cascade_docs,
                cascade_deleted,
                _,
                cascade_used,
                cascade_complete,
            ) = await cls._run_project_cascade(
                http,
                cfg=cfg,
                workspace_name=workspace_name,
                project=project,
                project_gid=project_gid,
                project_acl_raw=project_acl_raw,
                known_gids=known_gids,
                already_emitted=upserted_ids,
                ctx=ctx,
                cap=cap,
                budget=budget,
            )
            upserts.extend(cascade_docs)
            deleted.update(cascade_deleted)
            used += cascade_used
            if not cascade_complete:
                incomplete = True

        proj_state["modified_since"] = high_water
        proj_state["task_gids"] = sorted(known_gids)
        if not incomplete:
            proj_state["acl_hash"] = live_acl_hash

        return (
            SyncPage(
                upserts=tuple(upserts),
                deleted_external_ids=frozenset(deleted),
                next_cursor=_encode_cursor(
                    workspace_gid=cfg.workspace_gid,
                    projects=cursor_projects,
                    since=since,
                    mode="modified_since",
                ),
                stale_scope_ids=frozenset(stale_scopes),
                integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
            ),
            used,
        )

    @classmethod
    async def _run_project_cascade(
        cls,
        http: httpx.AsyncClient,
        *,
        cfg: _AsanaConfig,
        workspace_name: str,
        project: Mapping[str, Any],
        project_gid: str,
        project_acl_raw: Mapping[str, object],
        known_gids: set[str],
        already_emitted: set[str],
        ctx: AclMappingContext | None,
        cap: int,
        budget: int,
    ) -> tuple[list[FetchedDoc], set[str], set[str] | None, int, bool]:
        """Re-examine a project and its tasks under a new ACL within ``budget``.

        Returns ``(docs, deleted_ids, live_task_gids, used, complete)``.
        """
        logger = get_logger(__name__)
        try:
            tasks = await api.list_project_tasks(http, project_gid)
        except ConnectorError:
            logger.warning("asana_cascade_enumeration_failed", project_gid=project_gid)
            return [], set(), None, 0, False

        docs: list[FetchedDoc] = []
        deleted: set[str] = set()
        used = 0
        complete = True

        project_principals = cls.map_acl(project_acl_raw, ctx) if ctx is not None else frozenset()
        project_scope = frozenset({f"workspace:{cfg.workspace_gid}", f"project:{project_gid}"})
        proj_ext_id = f"project:{project_gid}"
        if proj_ext_id not in already_emitted:
            docs.append(
                cls._build_project_doc(
                    project,
                    project_gid=project_gid,
                    workspace_name=workspace_name,
                    acl=SourceAcl(principals=project_principals, scope_ids=project_scope),
                )
            )
            already_emitted.add(proj_ext_id)

        live_gids: set[str] = set()
        for task in tasks:
            task_gid = task.get("gid")
            if not isinstance(task_gid, str) or not task_gid:
                complete = False
                continue
            if not cfg.include_completed and task.get("completed") is True:
                continue
            live_gids.add(task_gid)
            task_ext_id = f"task:{task_gid}"
            if task_ext_id in already_emitted:
                continue
            if used >= budget:
                complete = False
                continue
            task_docs, _ = await cls._build_task_docs(
                http,
                task,
                cfg=cfg,
                workspace_name=workspace_name,
                project=project,
                project_gid=project_gid,
                project_acl_raw=project_acl_raw,
                ctx=ctx,
                cap=cap,
            )
            docs.extend(task_docs)
            already_emitted.add(task_ext_id)
            used += 1

        for removed_gid in sorted(known_gids - live_gids):
            deleted.add(f"task:{removed_gid}")

        return docs, deleted, live_gids, used, complete

    # --- shared builders -----------------------------------------------------

    @classmethod
    async def _resolve_projects(
        cls, http: httpx.AsyncClient, *, cfg: _AsanaConfig
    ) -> list[dict[str, Any]]:
        if cfg.project_gids is None:
            return await api.list_workspace_projects(http, cfg.workspace_gid)
        projects: list[dict[str, Any]] = []
        for gid in cfg.project_gids:
            projects.append(await api.get_project(http, gid))
        return projects

    @classmethod
    async def _fetch_project_memberships(
        cls, http: httpx.AsyncClient, project_gid: str
    ) -> list[dict[str, Any]]:
        """Fetch authoritative project memberships with bounded retry (fail closed)."""
        logger = get_logger(__name__)
        last_exc: ConnectorError | None = None
        for _ in range(_ACL_FETCH_ATTEMPTS):
            try:
                return await api.list_project_memberships(http, project_gid)
            except CursorExpiredError:
                raise
            except ConnectorError as exc:
                last_exc = exc
        logger.warning(
            "asana_memberships_fetch_failed",
            project_gid=project_gid,
            code=last_exc.code if last_exc is not None else "unknown",
        )
        raise _AclUnavailable(project_gid)

    @classmethod
    def _build_project_doc(
        cls,
        project: Mapping[str, Any],
        *,
        project_gid: str,
        workspace_name: str,
        acl: SourceAcl,
    ) -> FetchedDoc:
        name = str(project.get("name") or project_gid)
        text = _format_project_text(project, workspace_name=workspace_name)
        return FetchedDoc(
            title=f"Asana Project: {name}",
            text=text,
            url=_project_deep_link(project, project_gid=project_gid),
            external_id=f"project:{project_gid}",
            modified_at=_parse_iso_utc(project.get("modified_at")),
            acl=acl,
        )

    @classmethod
    async def _build_task_docs(
        cls,
        http: httpx.AsyncClient,
        task: Mapping[str, Any],
        *,
        cfg: _AsanaConfig,
        workspace_name: str,
        project: Mapping[str, Any],
        project_gid: str,
        project_acl_raw: Mapping[str, object],
        ctx: AclMappingContext | None,
        cap: int,
    ) -> tuple[list[FetchedDoc], int]:
        """Build the task document + any supported downloadable attachments."""
        task_gid = str(task["gid"])
        project_name = str(project.get("name") or project_gid)
        task_name = str(task.get("name") or task_gid)
        task_url = _task_deep_link(task, project_gid=project_gid, task_gid=task_gid)

        task_acl_raw = _build_task_acl_raw(project_acl_raw, task)
        principals = cls.map_acl(task_acl_raw, ctx) if ctx is not None else frozenset()
        scope_ids = frozenset(
            {
                f"workspace:{cfg.workspace_gid}",
                f"project:{project_gid}",
                f"task:{task_gid}",
            }
        )
        task_acl = SourceAcl(principals=principals, scope_ids=scope_ids)

        stories: list[dict[str, Any]] = []
        if cfg.include_comments:
            stories = await api.list_task_stories(http, task_gid)

        attachments: list[dict[str, Any]] = []
        if cfg.include_attachments:
            attachments = await api.list_task_attachments(http, task_gid)

        text = _format_task_text(
            task,
            workspace_name=workspace_name,
            project_name=project_name,
            project_gid=project_gid,
            stories=stories,
            attachments=attachments,
        )
        task_doc = FetchedDoc(
            title=f"[{project_name}] {task_name}",
            text=text,
            url=task_url,
            external_id=f"task:{task_gid}",
            modified_at=_parse_iso_utc(task.get("modified_at")),
            acl=task_acl,
        )

        docs: list[FetchedDoc] = [task_doc]
        skipped = 0

        if cfg.include_attachments:
            for att in attachments:
                att_gid = att.get("gid")
                if not isinstance(att_gid, str) or not att_gid:
                    skipped += 1
                    continue
                mime = _resolve_attachment_mime(att)
                download_url = att.get("download_url")
                if (
                    mime is None
                    or not isinstance(download_url, str)
                    or not api.is_pinned_asana_url(download_url)
                ):
                    skipped += 1
                    continue
                declared_size = att.get("size")
                if isinstance(declared_size, int) and declared_size > cap:
                    skipped += 1
                    continue
                payload = await api.download_attachment(http, download_url, max_bytes=cap)
                if payload is None:
                    skipped += 1
                    continue
                att_name = str(att.get("name") or att_gid)
                att_url = _attachment_deep_link(att, task_url=task_url, attachment_gid=att_gid)
                docs.append(
                    FetchedDoc(
                        title=f"[{project_name}] {task_name} — {att_name}",
                        text="",
                        url=att_url,
                        external_id=f"attachment:{att_gid}",
                        modified_at=_parse_iso_utc(att.get("created_at")),
                        acl=task_acl,
                        data=payload,
                        mime_type=mime,
                    )
                )

        return docs, skipped


__all__ = (
    "AsanaConnector",
    "_CASCADE_REFETCH_BUDGET",
    "_decode_cursor",
    "_encode_cursor",
    "_hash_acl",
    "extract_html_notes",
)
