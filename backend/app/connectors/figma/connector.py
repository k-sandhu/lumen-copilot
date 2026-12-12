"""The Figma connector — read-only sync, project/team ACL mirroring & incremental sync.

Issue #1162, ADR-0019 §2/§3/§4/§5. The single module boundary that talks to
Figma (ADR-0004): plain httpx against Figma REST v1 API over the framework's
guarded, authenticated ``run.http`` — no vendor SDK, no vault/DB/config-secret
access from connector code (ADR-0019 §4 prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Figma OAuth 2.0 endpoints + pinned host set
  (``www.figma.com``, ``api.figma.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe (``GET /v1/me``);
* ``sync(source, run)`` — full read-only enumeration of configured team
  projects, files (structured page/frame names, text nodes, component
  descriptions, and design comments), and Figma deep links
  (``https://www.figma.com/file/<key>``), capturing the baseline cursor before
  enumeration begins;
* ``fetch_changes(source, cursor, run)`` — incremental ``last_modified`` /
  version & ACL-fingerprint replay yielding atomic :class:`SyncPage` batches
  with deleted-file reconciliation, team/project permission cascade
  invalidation (``stale_scope_ids`` + budget-bounded descendant re-examination),
  and fail-closed ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed team/project/file ACL mapper
  (:mod:`app.connectors.figma.acl`).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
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
from app.connectors.figma import api
from app.connectors.figma.acl import build_file_acl_payload
from app.connectors.figma.acl import map_acl as _map_acl_impl
from app.connectors.oauth import OAuthSpec
from app.domain.entities import Source

# Validation patterns preventing path traversal and malformed identifiers.
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

# Whitespace normalization for extracted Figma text nodes and descriptions.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Allowed user-supplied top-level config keys (closed set, INV-8).
_USER_CONFIG_KEYS = frozenset(
    {
        "team_id",
        "project_ids",
        "include_comments",
        "include_branch_data",
    }
)

# Stored config may additionally carry framework-attached ``collection_id``.
_STORED_CONFIG_KEYS = frozenset(
    {
        "team_id",
        "project_ids",
        "include_comments",
        "include_branch_data",
        "collection_id",
    }
)

# Container node types whose names are emitted as structural labels.
_CONTAINER_NODE_LABELS = MappingProxyType(
    {
        "FRAME": "Frame",
        "SECTION": "Section",
        "COMPONENT": "Component",
        "COMPONENT_SET": "Component Set",
        "GROUP": "Group",
    }
)

# Node types that carry text content in ``characters``.
_TEXT_NODE_TYPES = frozenset({"TEXT", "STICKY", "SHAPE_WITH_TEXT", "TABLE_CELL", "CONNECTOR"})

# Defensive cap on document tree nodes walked per Figma file.
_MAX_NODES_PER_FILE = 10_000

# Per-run descendant re-examination budget on a team/project ACL cascade
# (ADR-0019 §3). More affected files than this ⇒ PageIntegrity.INCOMPLETE.
_CASCADE_REFETCH_BUDGET = 200

# Cursor schema version.
_CURSOR_VERSION = 1


@dataclass(frozen=True, slots=True)
class _FigmaConfig:
    """Validated Figma source configuration."""

    team_id: str
    project_ids: tuple[str, ...]
    include_comments: bool
    include_branch_data: bool

    def allows_project(self, project_id: str) -> bool:
        if not self.project_ids:
            return True
        return project_id in self.project_ids


@dataclass(frozen=True, slots=True)
class _FileCursorEntry:
    """Per-file cursor bookmark (``last_modified`` + ``version``)."""

    last_modified: str
    version: str | None


@dataclass(frozen=True, slots=True)
class _ProjectCursorEntry:
    """Per-project cursor bookmark (``acl_hash`` + known file bookmarks)."""

    acl_hash: str
    files: dict[str, _FileCursorEntry]


@dataclass(frozen=True, slots=True)
class _CursorState:
    """Decoded incremental sync cursor state."""

    team_id: str
    since: str
    team_acl_hash: str
    projects: dict[str, _ProjectCursorEntry]


def _normalize_ws(text: str) -> str:
    collapsed = _WS_RUN.sub(" ", text)
    collapsed = _BLANK_LINES.sub("\n\n", collapsed)
    return "\n".join(line.strip() for line in collapsed.splitlines()).strip()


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


def _hash_permissions(payload: Mapping[str, Any]) -> str:
    """Deterministic fingerprint of a provider permissions payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _encode_cursor(
    *,
    team_id: str,
    since: str,
    team_acl_hash: str,
    projects: Mapping[str, _ProjectCursorEntry],
) -> str:
    encoded_projects: dict[str, object] = {}
    for pid in sorted(projects):
        proj = projects[pid]
        encoded_files: dict[str, object] = {}
        for fkey in sorted(proj.files):
            entry = proj.files[fkey]
            file_obj: dict[str, object] = {"last_modified": entry.last_modified}
            if entry.version is not None:
                file_obj["version"] = entry.version
            encoded_files[fkey] = file_obj
        encoded_projects[pid] = {
            "acl_hash": proj.acl_hash,
            "files": encoded_files,
        }
    return json.dumps(
        {
            "v": _CURSOR_VERSION,
            "team_id": team_id,
            "since": since,
            "team_acl_hash": team_acl_hash,
            "projects": encoded_projects,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(cursor: str, *, expected_team_id: str) -> _CursorState:
    """Validate and decode a Figma sync cursor; raises CursorExpiredError on mismatch."""
    if not isinstance(cursor, str) or not cursor:
        raise CursorExpiredError("figma cursor is empty")
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("figma cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("figma cursor version mismatch")
    if parsed.get("team_id") != expected_team_id:
        raise CursorExpiredError("figma cursor team_id mismatch")
    since = parsed.get("since")
    if not isinstance(since, str) or _parse_iso_utc(since) is None:
        raise CursorExpiredError("figma cursor missing valid since timestamp")
    team_acl_hash = parsed.get("team_acl_hash")
    if not isinstance(team_acl_hash, str) or not team_acl_hash:
        raise CursorExpiredError("figma cursor missing team_acl_hash")
    raw_projects = parsed.get("projects")
    if not isinstance(raw_projects, dict):
        raise CursorExpiredError("figma cursor missing projects map")

    projects: dict[str, _ProjectCursorEntry] = {}
    for pid, proj_obj in raw_projects.items():
        if not isinstance(pid, str) or not pid or not isinstance(proj_obj, dict):
            raise CursorExpiredError("figma cursor contains malformed project entry")
        acl_hash = proj_obj.get("acl_hash")
        raw_files = proj_obj.get("files")
        if not isinstance(acl_hash, str) or not acl_hash or not isinstance(raw_files, dict):
            raise CursorExpiredError("figma cursor project entry missing acl_hash or files")
        files: dict[str, _FileCursorEntry] = {}
        for fkey, file_obj in raw_files.items():
            if not isinstance(fkey, str) or not fkey or not isinstance(file_obj, dict):
                raise CursorExpiredError("figma cursor contains malformed file entry")
            lm = file_obj.get("last_modified")
            ver = file_obj.get("version")
            if not isinstance(lm, str) or not lm:
                raise CursorExpiredError("figma cursor file entry missing last_modified")
            if ver is not None and not isinstance(ver, str):
                raise CursorExpiredError("figma cursor file entry has invalid version")
            files[fkey] = _FileCursorEntry(last_modified=lm, version=ver)
        projects[pid] = _ProjectCursorEntry(acl_hash=acl_hash, files=files)

    return _CursorState(
        team_id=expected_team_id,
        since=since,
        team_acl_hash=team_acl_hash,
        projects=projects,
    )


def _parse_config(
    config: Mapping[str, object], *, allow_framework_keys: bool = False
) -> _FigmaConfig:
    """Validate and parse Figma connector config; raises ConnectorConfigError."""
    if not isinstance(config, Mapping):
        raise ConnectorConfigError("figma config must be a JSON object")
    allowed = _STORED_CONFIG_KEYS if allow_framework_keys else _USER_CONFIG_KEYS
    unknown = sorted(set(config.keys()) - allowed)
    if unknown:
        raise ConnectorConfigError(f"unknown figma config key(s): {', '.join(unknown)}")

    team_id = config.get("team_id")
    if not isinstance(team_id, str) or not _ID_RE.match(team_id.strip()):
        raise ConnectorConfigError(
            "team_id must be a non-empty alphanumeric/hyphen/underscore identifier"
        )
    normalized_team = team_id.strip()

    project_ids: tuple[str, ...] = ()
    if "project_ids" in config and config["project_ids"] is not None:
        raw_projects = config["project_ids"]
        if not isinstance(raw_projects, list) or not raw_projects:
            raise ConnectorConfigError("project_ids must be a non-empty list of project id strings")
        seen: set[str] = set()
        normalized_projects: list[str] = []
        for entry in raw_projects:
            if not isinstance(entry, str) or not entry.strip():
                raise ConnectorConfigError("each project_ids entry must be a non-empty string")
            pid = entry.strip()
            if not _ID_RE.match(pid):
                raise ConnectorConfigError(f"invalid figma project id {entry!r}")
            if pid not in seen:
                seen.add(pid)
                normalized_projects.append(pid)
        project_ids = tuple(sorted(normalized_projects))

    include_comments = config.get("include_comments", True)
    if not isinstance(include_comments, bool):
        raise ConnectorConfigError("include_comments must be a boolean")

    include_branch_data = config.get("include_branch_data", False)
    if not isinstance(include_branch_data, bool):
        raise ConnectorConfigError("include_branch_data must be a boolean")

    return _FigmaConfig(
        team_id=normalized_team,
        project_ids=project_ids,
        include_comments=include_comments,
        include_branch_data=include_branch_data,
    )


def _effective_acl_ctx(ctx: AclMappingContext | None) -> AclMappingContext:
    """Fail closed without an identity snapshot (allocated per call, P3-safe)."""
    if ctx is not None:
        return ctx
    return AclMappingContext(
        email_to_user_id=MappingProxyType({}),
        evaluated_at=datetime.fromtimestamp(0, tz=UTC),
    )


def _file_deep_link(file_key: str) -> str:
    """Construct the canonical Figma file deep link."""
    return f"https://www.figma.com/file/{quote(file_key, safe='')}"


def _extract_node_lines(document: Mapping[str, Any]) -> list[str]:
    """Iteratively extract page/frame names and text nodes from a Figma document tree."""
    lines: list[str] = []
    pages = document.get("children")
    if not isinstance(pages, list):
        return lines

    visited = 0
    for page in pages:
        if visited >= _MAX_NODES_PER_FILE:
            break
        if not isinstance(page, Mapping):
            continue
        visited += 1
        page_name = page.get("name")
        if isinstance(page_name, str) and page_name.strip():
            lines.append("")
            lines.append(f"## Page: {_normalize_ws(page_name)}")

        raw_children = page.get("children")
        if not isinstance(raw_children, list):
            continue
        # Explicit LIFO stack preserves document pre-order without recursion limits.
        stack: list[object] = list(reversed(raw_children))
        while stack and visited < _MAX_NODES_PER_FILE:
            node = stack.pop()
            if not isinstance(node, Mapping):
                continue
            visited += 1
            node_type = node.get("type")
            node_name = node.get("name")
            label = _CONTAINER_NODE_LABELS.get(node_type) if isinstance(node_type, str) else None
            if label is not None and isinstance(node_name, str) and node_name.strip():
                lines.append(f"### {label}: {_normalize_ws(node_name)}")

            characters = node.get("characters")
            if (
                isinstance(characters, str)
                and characters.strip()
                and (not isinstance(node_type, str) or node_type in _TEXT_NODE_TYPES)
            ):
                lines.append(_normalize_ws(characters))

            children = node.get("children")
            if isinstance(children, list) and children:
                stack.extend(reversed(children))
    return lines


def _extract_component_lines(file_payload: Mapping[str, Any]) -> list[str]:
    """Extract component and component-set names & descriptions."""
    entries: list[tuple[str, str]] = []
    for field_name in ("components", "componentSets"):
        bucket = file_payload.get(field_name)
        if not isinstance(bucket, Mapping):
            continue
        for comp_id in sorted(bucket):
            meta = bucket[comp_id]
            if not isinstance(meta, Mapping):
                continue
            name = meta.get("name")
            desc = meta.get("description")
            clean_name = _normalize_ws(name) if isinstance(name, str) and name.strip() else ""
            clean_desc = _normalize_ws(desc) if isinstance(desc, str) and desc.strip() else ""
            if clean_name or clean_desc:
                entries.append((clean_name or str(comp_id), clean_desc))

    if not entries:
        return []
    lines = ["", "## Components"]
    for name, desc in entries:
        if desc:
            lines.append(f"- {name}: {desc}")
        else:
            lines.append(f"- {name}")
    return lines


def _comment_author(comment: Mapping[str, Any]) -> str:
    user = comment.get("user")
    if isinstance(user, Mapping):
        handle = user.get("handle")
        email = user.get("email")
        if isinstance(handle, str) and handle.strip():
            if isinstance(email, str) and email.strip():
                return f"{handle.strip()} <{email.strip()}>"
            return handle.strip()
        if isinstance(email, str) and email.strip():
            return email.strip()
    return "Unknown"


def _extract_comment_lines(comments: Sequence[Mapping[str, Any]]) -> list[str]:
    """Format non-deleted Figma design comments into structured text lines."""
    rendered: list[str] = []
    for comment in comments:
        if comment.get("deleted_at") or comment.get("deleted"):
            continue
        message = comment.get("message")
        if not isinstance(message, str) or not message.strip():
            continue
        author = _comment_author(comment)
        created = comment.get("created_at")
        stamp = f" ({created})" if isinstance(created, str) and created else ""
        resolved = " [resolved]" if comment.get("resolved_at") else ""
        prefix = "  - Reply by " if comment.get("parent_id") else "- "
        rendered.append(f"{prefix}{author}{stamp}{resolved}: {_normalize_ws(message)}")
    if not rendered:
        return []
    return ["", "## Comments", *rendered]


def extract_file_text(
    file_payload: Mapping[str, Any],
    *,
    team_id: str,
    team_name: str | None,
    project_id: str,
    project_name: str,
    comments: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Build clean structured plain text from a Figma file payload + comments."""
    raw_name = file_payload.get("name")
    file_name = _normalize_ws(raw_name) if isinstance(raw_name, str) and raw_name.strip() else ""
    lines = [
        f"Figma File: {file_name or 'Untitled'}",
        f"Team: {team_name} ({team_id})" if team_name else f"Team: {team_id}",
        f"Project: {project_name} ({project_id})",
    ]
    version = file_payload.get("version")
    if isinstance(version, str) and version.strip():
        lines.append(f"Version: {version.strip()}")

    document = file_payload.get("document")
    if isinstance(document, Mapping):
        lines.extend(_extract_node_lines(document))

    lines.extend(_extract_component_lines(file_payload))
    lines.extend(_extract_comment_lines(comments))
    return _normalize_ws("\n".join(lines))


def _expand_project_files(
    raw_files: Sequence[object],
    *,
    include_branch_data: bool,
) -> tuple[list[tuple[str, str | None, str | None]], bool]:
    """Extract ``(file_key, last_modified, version)`` tuples from a project listing.

    Returns ``(entries, incomplete)`` where ``incomplete=True`` signals a
    malformed entry whose identity/state could not be proven.
    """
    entries: list[tuple[str, str | None, str | None]] = []
    seen: set[str] = set()
    incomplete = False
    for item in raw_files:
        if not isinstance(item, Mapping):
            incomplete = True
            continue
        key = item.get("key")
        if not isinstance(key, str) or not key.strip():
            incomplete = True
            continue
        clean_key = key.strip()
        lm = item.get("last_modified")
        last_mod = lm if isinstance(lm, str) and lm else None
        ver = item.get("version")
        version = ver if isinstance(ver, str) and ver else None
        if clean_key not in seen:
            seen.add(clean_key)
            entries.append((clean_key, last_mod, version))
        if include_branch_data:
            branches = item.get("branches")
            if isinstance(branches, list):
                for branch in branches:
                    if not isinstance(branch, Mapping):
                        continue
                    bkey = branch.get("key")
                    if not isinstance(bkey, str) or not bkey.strip():
                        continue
                    clean_bkey = bkey.strip()
                    if clean_bkey in seen:
                        continue
                    seen.add(clean_bkey)
                    blm = branch.get("last_modified")
                    entries.append(
                        (
                            clean_bkey,
                            blm if isinstance(blm, str) and blm else last_mod,
                            None,
                        )
                    )
    return entries, incomplete


def _is_file_metadata_unprovable(file_payload: Mapping[str, Any]) -> bool:
    """True when a fetched file response lacks basic document/title/timestamp metadata."""
    return (
        file_payload.get("document") is None
        and file_payload.get("name") is None
        and file_payload.get("lastModified") is None
    )


def _build_file_doc(
    *,
    file_key: str,
    file_payload: Mapping[str, Any],
    comments: Sequence[Mapping[str, Any]],
    team_id: str,
    team_name: str | None,
    project_id: str,
    project_name: str,
    principals: frozenset[str],
    listing_last_modified: str | None,
) -> FetchedDoc:
    raw_name = file_payload.get("name")
    title = (
        _normalize_ws(raw_name)
        if isinstance(raw_name, str) and raw_name.strip()
        else f"Figma File {file_key}"
    )
    text = extract_file_text(
        file_payload,
        team_id=team_id,
        team_name=team_name,
        project_id=project_id,
        project_name=project_name,
        comments=comments,
    )
    mod_raw = file_payload.get("lastModified") or listing_last_modified
    modified_at = _parse_iso_utc(mod_raw)
    scope_ids = frozenset({f"team:{team_id}", f"project:{project_id}", f"file:{file_key}"})
    return FetchedDoc(
        title=title,
        text=text,
        url=_file_deep_link(file_key),
        external_id=f"file:{file_key}",
        modified_at=modified_at,
        acl=SourceAcl(principals=principals, scope_ids=scope_ids),
    )


@dataclass(frozen=True, eq=False, repr=False)
class FigmaConnector:
    """Managed read-only Figma connector (Issue #1162, ADR-0019)."""

    name = "figma"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise Figma source config (closed set, INV-8)."""
        parsed = _parse_config(config, allow_framework_keys=False)
        out: dict[str, object] = {
            "team_id": parsed.team_id,
            "include_comments": parsed.include_comments,
            "include_branch_data": parsed.include_branch_data,
        }
        if parsed.project_ids:
            out["project_ids"] = list(parsed.project_ids)
        return out

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Figma OAuth 2.0 endpoints + pinned host set (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://www.figma.com/oauth",
            token_url="https://api.figma.com/v1/oauth/token",
            scopes=(
                "file_content:read",
                "file_metadata:read",
                "file_comments:read",
                "projects:read",
                "current_user:read",
            ),
            client_id=get_settings().figma_oauth_client_id,
            client_secret=get_settings().figma_oauth_client_secret,
            allowed_hosts=("www.figma.com", "api.figma.com"),
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange Figma identity probe (``GET /v1/me``)."""
        return await api.fetch_me_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed Figma team/project/file ACL mapper (see ``acl.py``)."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe (``GET /v1/me``); reports faults, never raises."""
        try:
            email = await api.fetch_me_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of configured Figma team projects & files.

        Captures the baseline timestamp **before** enumeration begins so the
        first incremental replay covers any file edits made mid-enumeration
        (ADR-0019 §3).
        """
        cfg = _parse_config(source.config, allow_framework_keys=True)
        ctx = _effective_acl_ctx(run.acl_context)

        # 1. Capture baseline timestamp BEFORE enumeration begins.
        baseline_since = _format_iso_utc(datetime.now(UTC))

        # 2. Fetch team projects and team-level permissions.
        team_payload = await api.list_team_projects(run.http, team_id=cfg.team_id)
        team_name_raw = team_payload.get("name")
        team_name = (
            team_name_raw.strip()
            if isinstance(team_name_raw, str) and team_name_raw.strip()
            else None
        )
        team_permissions = await api.get_team_permissions(run.http, team_id=cfg.team_id)
        team_acl_hash = _hash_permissions(team_permissions)

        raw_projects = team_payload.get("projects")
        projects_list = raw_projects if isinstance(raw_projects, list) else []

        docs: list[FetchedDoc] = []
        skipped = 0
        cursor_projects: dict[str, _ProjectCursorEntry] = {}

        for proj in projects_list:
            if not isinstance(proj, Mapping):
                continue
            pid_raw = proj.get("id")
            if not isinstance(pid_raw, str) or not pid_raw.strip():
                continue
            project_id = pid_raw.strip()
            if not cfg.allows_project(project_id):
                continue
            pname_raw = proj.get("name")
            project_name = (
                pname_raw.strip()
                if isinstance(pname_raw, str) and pname_raw.strip()
                else project_id
            )

            project_permissions = await api.get_project_permissions(run.http, project_id=project_id)
            if project_permissions.get("incomplete") is True:
                skipped += 1
                continue
            project_acl_hash = _hash_permissions(project_permissions)

            files_payload = await api.list_project_files(
                run.http,
                project_id=project_id,
                branch_data=cfg.include_branch_data,
            )
            raw_files = files_payload.get("files") if isinstance(files_payload, Mapping) else []
            file_entries, _ = _expand_project_files(
                raw_files if isinstance(raw_files, list) else [],
                include_branch_data=cfg.include_branch_data,
            )

            cursor_files: dict[str, _FileCursorEntry] = {}
            for file_key, listing_lm, listing_ver in file_entries:
                file_payload = await api.get_file(
                    run.http,
                    file_key=file_key,
                    branch_data=cfg.include_branch_data,
                    allow_not_found=True,
                )
                if file_payload is None or _is_file_metadata_unprovable(file_payload):
                    skipped += 1
                    continue

                comments: list[dict[str, Any]] = []
                if cfg.include_comments:
                    comments = await api.list_file_comments(run.http, file_key=file_key)

                raw_acl = build_file_acl_payload(
                    team_permissions, project_permissions, file_payload
                )
                principals = cls.map_acl(raw_acl, ctx)

                doc = _build_file_doc(
                    file_key=file_key,
                    file_payload=file_payload,
                    comments=comments,
                    team_id=cfg.team_id,
                    team_name=team_name,
                    project_id=project_id,
                    project_name=project_name,
                    principals=principals,
                    listing_last_modified=listing_lm,
                )
                docs.append(doc)

                file_lm_raw = file_payload.get("lastModified") or listing_lm or baseline_since
                file_lm = (
                    file_lm_raw if isinstance(file_lm_raw, str) and file_lm_raw else baseline_since
                )
                file_ver_raw = file_payload.get("version") or listing_ver
                file_ver = file_ver_raw if isinstance(file_ver_raw, str) and file_ver_raw else None
                cursor_files[file_key] = _FileCursorEntry(
                    last_modified=file_lm,
                    version=file_ver,
                )

            cursor_projects[project_id] = _ProjectCursorEntry(
                acl_hash=project_acl_hash,
                files=cursor_files,
            )

        baseline_cursor = _encode_cursor(
            team_id=cfg.team_id,
            since=baseline_since,
            team_acl_hash=team_acl_hash,
            projects=cursor_projects,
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
        """Incremental ``last_modified`` / version & ACL-cascade replay (ADR-0019 §3).

        Yields one :class:`SyncPage` per in-scope project (or one terminal page
        when zero projects remain) so the framework commits mutations,
        ``stale_scope_ids``, and ``next_cursor`` atomically per page:

        * Invalid/corrupt/mismatched cursor raises :class:`CursorExpiredError`
          **before** any page is yielded.
        * Files removed from a project or whole removed projects are emitted in
          ``deleted_external_ids``.
        * Team or project permission hash drift emits ``stale_scope_ids``
          (``team:<id>`` / ``project:<id>``) and re-examines descendants within
          :data:`_CASCADE_REFETCH_BUDGET`.
        * Descendant enumeration failure, cascade budget exhaustion, or
          incomplete/malformed provider metadata sets
          ``PageIntegrity.INCOMPLETE`` (fail closed source-wide).
        """
        cfg = _parse_config(source.config, allow_framework_keys=True)
        ctx = _effective_acl_ctx(run.acl_context)
        state = _decode_cursor(cursor, expected_team_id=cfg.team_id)

        team_payload = await api.list_team_projects(run.http, team_id=cfg.team_id)
        team_name_raw = team_payload.get("name")
        team_name = (
            team_name_raw.strip()
            if isinstance(team_name_raw, str) and team_name_raw.strip()
            else None
        )
        team_permissions = await api.get_team_permissions(run.http, team_id=cfg.team_id)
        current_team_acl_hash = _hash_permissions(team_permissions)
        team_acl_changed = current_team_acl_hash != state.team_acl_hash

        raw_projects = team_payload.get("projects")
        projects_list = raw_projects if isinstance(raw_projects, list) else []

        in_scope: list[tuple[str, str]] = []
        in_scope_ids: set[str] = set()
        for proj in projects_list:
            if not isinstance(proj, Mapping):
                continue
            pid_raw = proj.get("id")
            if not isinstance(pid_raw, str) or not pid_raw.strip():
                continue
            pid = pid_raw.strip()
            if not cfg.allows_project(pid):
                continue
            pname_raw = proj.get("name")
            pname = pname_raw.strip() if isinstance(pname_raw, str) and pname_raw.strip() else pid
            in_scope.append((pid, pname))
            in_scope_ids.add(pid)

        # Working copy of cursor projects updated per yielded page.
        working_projects: dict[str, _ProjectCursorEntry] = dict(state.projects)
        removed_deletes: set[str] = set()
        removed_scopes: set[str] = set()
        for old_pid in sorted(set(state.projects) - in_scope_ids):
            removed_scopes.add(f"project:{old_pid}")
            for old_fkey in state.projects[old_pid].files:
                removed_deletes.add(f"file:{old_fkey}")
            working_projects.pop(old_pid, None)

        high_water_since = state.since

        if not in_scope:
            stale = set(removed_scopes)
            if team_acl_changed:
                stale.add(f"team:{cfg.team_id}")
            next_cursor = _encode_cursor(
                team_id=cfg.team_id,
                since=high_water_since,
                team_acl_hash=current_team_acl_hash,
                projects=working_projects,
            )
            yield SyncPage(
                upserts=(),
                deleted_external_ids=frozenset(removed_deletes),
                next_cursor=next_cursor,
                stale_scope_ids=frozenset(stale),
                integrity=PageIntegrity.COMPLETE,
            )
            return

        refetch_budget = _CASCADE_REFETCH_BUDGET
        any_incomplete = False
        pending_removed_deletes = set(removed_deletes)
        pending_removed_scopes = set(removed_scopes)

        for index, (project_id, project_name) in enumerate(in_scope):
            upserts: list[FetchedDoc] = []
            deleted: set[str] = set(pending_removed_deletes)
            stale_scopes: set[str] = set(pending_removed_scopes)
            pending_removed_deletes.clear()
            pending_removed_scopes.clear()
            incomplete = False

            prev_proj = working_projects.get(project_id)
            prev_files = prev_proj.files if prev_proj is not None else {}

            try:
                project_permissions = await api.get_project_permissions(
                    run.http, project_id=project_id
                )
            except ConnectorError:
                if team_acl_changed:
                    stale_scopes.add(f"team:{cfg.team_id}")
                    stale_scopes.add(f"project:{project_id}")
                    any_incomplete = True
                    next_cursor = _encode_cursor(
                        team_id=cfg.team_id,
                        since=high_water_since,
                        team_acl_hash=state.team_acl_hash,
                        projects=working_projects,
                    )
                    yield SyncPage(
                        upserts=(),
                        deleted_external_ids=frozenset(deleted),
                        next_cursor=next_cursor,
                        stale_scope_ids=frozenset(stale_scopes),
                        integrity=PageIntegrity.INCOMPLETE,
                    )
                    continue
                raise

            current_proj_acl_hash = _hash_permissions(project_permissions)
            project_acl_changed = (
                prev_proj is not None and current_proj_acl_hash != prev_proj.acl_hash
            )
            is_cascade = team_acl_changed or project_acl_changed

            if team_acl_changed:
                stale_scopes.add(f"team:{cfg.team_id}")
            if project_acl_changed:
                stale_scopes.add(f"project:{project_id}")
            if project_permissions.get("incomplete") is True:
                incomplete = True

            try:
                files_payload = await api.list_project_files(
                    run.http,
                    project_id=project_id,
                    branch_data=cfg.include_branch_data,
                    modified_since=None if is_cascade else state.since,
                )
            except ConnectorError:
                if is_cascade:
                    stale_scopes.add(f"project:{project_id}")
                    any_incomplete = True
                    next_cursor = _encode_cursor(
                        team_id=cfg.team_id,
                        since=high_water_since,
                        team_acl_hash=state.team_acl_hash,
                        projects=working_projects,
                    )
                    yield SyncPage(
                        upserts=(),
                        deleted_external_ids=frozenset(deleted),
                        next_cursor=next_cursor,
                        stale_scope_ids=frozenset(stale_scopes),
                        integrity=PageIntegrity.INCOMPLETE,
                    )
                    continue
                raise

            if files_payload is None:
                # HTTP 304 Not Modified (only reachable when not in a cascade).
                next_cursor = _encode_cursor(
                    team_id=cfg.team_id,
                    since=high_water_since,
                    team_acl_hash=current_team_acl_hash,
                    projects=working_projects,
                )
                yield SyncPage(
                    upserts=(),
                    deleted_external_ids=frozenset(deleted),
                    next_cursor=next_cursor,
                    stale_scope_ids=frozenset(stale_scopes),
                    integrity=PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE,
                )
                continue

            raw_files = files_payload.get("files")
            if not isinstance(raw_files, list):
                incomplete = True
                file_entries: list[tuple[str, str | None, str | None]] = []
            else:
                file_entries, listing_incomplete = _expand_project_files(
                    raw_files,
                    include_branch_data=cfg.include_branch_data,
                )
                if listing_incomplete:
                    incomplete = True

            current_keys = {entry[0] for entry in file_entries}
            for removed_key in sorted(set(prev_files) - current_keys):
                deleted.add(f"file:{removed_key}")

            updated_files: dict[str, _FileCursorEntry] = {}
            for file_key, listing_lm, listing_ver in file_entries:
                prev_entry = prev_files.get(file_key)
                content_changed = (
                    prev_entry is None
                    or (listing_lm is not None and listing_lm != prev_entry.last_modified)
                    or (listing_ver is not None and listing_ver != prev_entry.version)
                )

                if not content_changed and not is_cascade:
                    if prev_entry is not None:
                        updated_files[file_key] = prev_entry
                    continue

                if is_cascade and not content_changed:
                    if refetch_budget <= 0:
                        incomplete = True
                        if prev_entry is not None:
                            updated_files[file_key] = prev_entry
                        continue
                    refetch_budget -= 1

                try:
                    file_payload = await api.get_file(
                        run.http,
                        file_key=file_key,
                        branch_data=cfg.include_branch_data,
                        allow_not_found=True,
                    )
                except ConnectorError:
                    if is_cascade:
                        incomplete = True
                        if prev_entry is not None:
                            updated_files[file_key] = prev_entry
                        continue
                    raise

                if file_payload is None:
                    deleted.add(f"file:{file_key}")
                    continue

                if _is_file_metadata_unprovable(file_payload):
                    incomplete = True
                    if prev_entry is not None:
                        updated_files[file_key] = prev_entry
                    continue

                comments: list[dict[str, Any]] = []
                if cfg.include_comments:
                    try:
                        comments = await api.list_file_comments(run.http, file_key=file_key)
                    except ConnectorError:
                        if is_cascade:
                            incomplete = True
                            if prev_entry is not None:
                                updated_files[file_key] = prev_entry
                            continue
                        raise

                raw_acl = build_file_acl_payload(
                    team_permissions, project_permissions, file_payload
                )
                principals = cls.map_acl(raw_acl, ctx)

                doc = _build_file_doc(
                    file_key=file_key,
                    file_payload=file_payload,
                    comments=comments,
                    team_id=cfg.team_id,
                    team_name=team_name,
                    project_id=project_id,
                    project_name=project_name,
                    principals=principals,
                    listing_last_modified=listing_lm,
                )
                upserts.append(doc)

                file_lm_raw = file_payload.get("lastModified") or listing_lm or high_water_since
                file_lm = (
                    file_lm_raw
                    if isinstance(file_lm_raw, str) and file_lm_raw
                    else high_water_since
                )
                file_ver_raw = file_payload.get("version") or listing_ver
                file_ver = file_ver_raw if isinstance(file_ver_raw, str) and file_ver_raw else None
                updated_files[file_key] = _FileCursorEntry(
                    last_modified=file_lm,
                    version=file_ver,
                )
                mod_dt = _parse_iso_utc(file_lm)
                hw_dt = _parse_iso_utc(high_water_since)
                if mod_dt is not None and (hw_dt is None or mod_dt > hw_dt):
                    high_water_since = _format_iso_utc(mod_dt)

            if incomplete:
                any_incomplete = True

            # Only advance the project ACL hash when this project's cascade
            # completed cleanly; otherwise keep the old hash so a retry still
            # re-examines unfinished descendants.
            committed_proj_hash = (
                prev_proj.acl_hash
                if (incomplete and prev_proj is not None)
                else current_proj_acl_hash
            )
            working_projects[project_id] = _ProjectCursorEntry(
                acl_hash=committed_proj_hash,
                files=updated_files,
            )

            is_last_project = index == len(in_scope) - 1
            committed_team_hash = (
                current_team_acl_hash
                if (is_last_project and not any_incomplete)
                else state.team_acl_hash
            )
            next_cursor = _encode_cursor(
                team_id=cfg.team_id,
                since=high_water_since,
                team_acl_hash=committed_team_hash,
                projects=working_projects,
            )
            yield SyncPage(
                upserts=tuple(upserts),
                deleted_external_ids=frozenset(deleted),
                next_cursor=next_cursor,
                stale_scope_ids=frozenset(stale_scopes),
                integrity=PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE,
            )


__all__ = (
    "FigmaConnector",
    "extract_file_text",
)
