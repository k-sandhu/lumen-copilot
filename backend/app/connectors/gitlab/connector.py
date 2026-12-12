"""The GitLab connector — read-only sync, ACL mirroring & incremental sync.

Issue #1151, ADR-0019 §2/§3/§5. The single module boundary that talks to
GitLab (ADR-0004): plain httpx against GitLab REST v4 API over the framework's
guarded, authenticated ``run.http`` — no vendor SDK, no vault/DB/config-secret
access from connector code (ADR-0019 §4 prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — GitLab OAuth 2.0 endpoints (``gitlab.com/oauth/authorize``,
  ``gitlab.com/oauth/token``, scope ``read_api``, pinned host ``gitlab.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe (``GET /api/v4/user``);
* ``sync(source, run)`` — full read-only enumeration of configured projects
  and groups (repository Markdown/docs/text files under size cap, issues +
  notes, merge requests + notes, and wiki pages with deep links), baseline
  cursor captured **before** enumeration begins;
* ``fetch_changes(source, cursor, run)`` — incremental per-project
  ``updated_after`` replay yielding atomic :class:`SyncPage` batches, handling
  deleted/archived projects, removed items, project/group ACL membership
  cascades (``stale_scope_ids`` + budget-bounded re-examination), and
  fail-closed ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed project visibility, feature access
  level, confidentiality, and project/group role ACL mirroring
  (:mod:`app.connectors.gitlab.acl`).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncIterator, Mapping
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
from app.connectors.gitlab import api
from app.connectors.gitlab.acl import map_acl as _map_acl_impl
from app.connectors.oauth import OAuthSpec
from app.core.logging import get_logger
from app.domain.entities import Source

# Validation regex for GitLab project/group numeric IDs or namespace paths
# (e.g. "12345", "acme/platform", "acme/sub-group/repo.docs").
_REF_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

# Cursor schema version.
_CURSOR_VERSION = 1

# Bounded member-ACL fetch retries per project (ADR-0019 §2 fail closed).
_ACL_FETCH_ATTEMPTS = 2

# Cascade re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "projects",
        "groups",
        "include_repo_files",
        "include_issues",
        "include_merge_requests",
        "include_wiki",
        "include_notes",
        "collection_id",
    }
)

# Repository doc/text file extensions and canonical root filenames.
_DOC_EXTENSIONS = frozenset(
    {
        ".md",
        ".markdown",
        ".mdx",
        ".rst",
        ".txt",
        ".adoc",
        ".asciidoc",
        ".org",
    }
)
_DOC_BASENAMES = frozenset(
    {
        "readme",
        "license",
        "changelog",
        "contributing",
        "architecture",
        "security",
        "codeowners",
        "authors",
        "notice",
    }
)
_SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "vendor",
        "dist",
        "build",
        "__pycache__",
        ".venv",
        "venv",
    }
)

# Item states representing deleted/removed items in incremental responses.
_DELETED_STATES = frozenset({"deleted", "removed"})


class _AclUnavailable(Exception):
    """A project's member ACL could not be fetched (fail closed)."""


class _CascadeBudgetExceeded(Exception):
    """Cascade re-examination exceeded the per-run budget (fail closed)."""


@dataclass(frozen=True, slots=True)
class _GitLabConfig:
    """Validated GitLab source configuration."""

    projects: tuple[str, ...]
    groups: tuple[str, ...]
    include_repo_files: bool
    include_issues: bool
    include_merge_requests: bool
    include_wiki: bool
    include_notes: bool


@dataclass(frozen=True, slots=True)
class _ProjectCursor:
    """Per-project incremental sync cursor state."""

    updated_after: str
    acl_fingerprint: str | None = None
    project_id: str | None = None


def _validate_ref(raw: object, *, field_name: str) -> str:
    """Validate one GitLab project/group numeric ID or path reference."""
    if not isinstance(raw, str):
        raise ConnectorConfigError(f"each {field_name} entry must be a string")
    trimmed = raw.strip().strip("/")
    if not trimmed or len(trimmed) > 255:
        raise ConnectorConfigError(f"invalid gitlab {field_name} reference {raw!r}")
    segments = trimmed.split("/")
    for segment in segments:
        if segment in {".", ".."} or not _REF_SEGMENT_RE.match(segment):
            raise ConnectorConfigError(f"invalid gitlab {field_name} reference {raw!r}")
    return trimmed


def _validate_ref_list(raw: object, *, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConnectorConfigError(f"{field_name} must be a list of project/group references")
    seen: set[str] = set()
    normalized: list[str] = []
    for item in raw:
        ref = _validate_ref(item, field_name=field_name)
        if ref not in seen:
            seen.add(ref)
            normalized.append(ref)
    return tuple(normalized)


def _parse_config(config: Mapping[str, object]) -> _GitLabConfig:
    """Validate and parse GitLab connector config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown gitlab config keys: {', '.join(unknown)}")

    projects = _validate_ref_list(config.get("projects"), field_name="projects")
    groups = _validate_ref_list(config.get("groups"), field_name="groups")
    if not projects and not groups:
        raise ConnectorConfigError(
            "gitlab config requires at least one project in 'projects' or group in 'groups'"
        )

    flags: dict[str, bool] = {}
    for flag_name in (
        "include_repo_files",
        "include_issues",
        "include_merge_requests",
        "include_wiki",
        "include_notes",
    ):
        val = config.get(flag_name, True)
        if not isinstance(val, bool):
            raise ConnectorConfigError(f"{flag_name} must be a boolean")
        flags[flag_name] = val

    return _GitLabConfig(
        projects=projects,
        groups=groups,
        include_repo_files=flags["include_repo_files"],
        include_issues=flags["include_issues"],
        include_merge_requests=flags["include_merge_requests"],
        include_wiki=flags["include_wiki"],
        include_notes=flags["include_notes"],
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


def _encode_cursor(project_cursors: Mapping[str, _ProjectCursor]) -> str:
    serialized: dict[str, dict[str, str]] = {}
    for key in sorted(project_cursors):
        entry = project_cursors[key]
        record: dict[str, str] = {"updated_after": entry.updated_after}
        if entry.acl_fingerprint is not None:
            record["acl_fingerprint"] = entry.acl_fingerprint
        if entry.project_id is not None:
            record["project_id"] = entry.project_id
        serialized[key] = record
    return json.dumps(
        {"v": _CURSOR_VERSION, "projects": serialized},
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(cursor: str, *, required_projects: tuple[str, ...]) -> dict[str, _ProjectCursor]:
    """Decode and validate a per-project cursor; raises CursorExpiredError on mismatch."""
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("gitlab cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("gitlab cursor version mismatch")
    projects = parsed.get("projects")
    if not isinstance(projects, dict):
        raise CursorExpiredError("gitlab cursor missing projects map")

    decoded: dict[str, _ProjectCursor] = {}
    for key, raw_entry in projects.items():
        if not isinstance(key, str) or not key:
            continue
        if isinstance(raw_entry, str):
            if _parse_iso_utc(raw_entry) is None:
                raise CursorExpiredError(f"gitlab cursor has invalid timestamp for project {key!r}")
            decoded[key] = _ProjectCursor(updated_after=raw_entry)
            continue
        if not isinstance(raw_entry, dict):
            raise CursorExpiredError(f"gitlab cursor has malformed entry for project {key!r}")
        updated_after = raw_entry.get("updated_after")
        if not isinstance(updated_after, str) or _parse_iso_utc(updated_after) is None:
            raise CursorExpiredError(
                f"gitlab cursor missing valid updated_after for project {key!r}"
            )
        acl_fp = raw_entry.get("acl_fingerprint")
        proj_id = raw_entry.get("project_id")
        decoded[key] = _ProjectCursor(
            updated_after=updated_after,
            acl_fingerprint=acl_fp if isinstance(acl_fp, str) and acl_fp else None,
            project_id=proj_id if isinstance(proj_id, str) and proj_id else None,
        )

    for project_ref in required_projects:
        if project_ref not in decoded:
            raise CursorExpiredError(
                f"gitlab cursor missing valid timestamp for project {project_ref!r}"
            )
    return decoded


def _acl_fingerprint(project: Mapping[str, Any], members: list[dict[str, object]]) -> str:
    """Stable SHA-256 fingerprint of a project's visibility, feature access, and members."""
    canonical_members = sorted(
        (
            {
                "type": m.get("type", "user"),
                "email": m.get("email"),
                "access_level": m.get("access_level"),
                "state": m.get("state"),
                "expires_at": m.get("expires_at"),
                "inherited": m.get("inherited"),
                "membership_type": m.get("membership_type"),
                "bot": m.get("bot"),
                "deleted": m.get("deleted"),
                "view": m.get("view"),
                "group_id": m.get("group_id"),
                "domain": m.get("domain"),
            }
            for m in members
        ),
        key=lambda item: json.dumps(item, sort_keys=True, default=str),
    )
    payload = {
        "visibility": project.get("visibility"),
        "repository_access_level": project.get("repository_access_level", "enabled"),
        "issues_access_level": project.get("issues_access_level", "enabled"),
        "merge_requests_access_level": project.get("merge_requests_access_level", "enabled"),
        "wiki_access_level": project.get("wiki_access_level", "enabled"),
        "wiki_enabled": project.get("wiki_enabled", True),
        "members": canonical_members,
    }
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _project_id_str(project: Mapping[str, Any]) -> str | None:
    raw_id = project.get("id")
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        return str(raw_id)
    if isinstance(raw_id, str) and raw_id.strip():
        return raw_id.strip()
    return None


def _project_path(project: Mapping[str, Any], fallback: str) -> str:
    for key in ("path_with_namespace", "name_with_namespace", "name"):
        val = project.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return fallback


def _project_web_url(project: Mapping[str, Any], project_path: str) -> str:
    web_url = project.get("web_url")
    if isinstance(web_url, str) and web_url.startswith("https://"):
        return web_url.rstrip("/")
    return f"https://{api.GITLAB_HOST}/{quote(project_path, safe='/')}"


def _project_scope_ids(project: Mapping[str, Any], project_id: str) -> frozenset[str]:
    scopes = {f"project:{project_id}"}
    namespace = project.get("namespace")
    if isinstance(namespace, Mapping) and namespace.get("kind") == "group":
        ns_id = namespace.get("id")
        if isinstance(ns_id, int) and not isinstance(ns_id, bool):
            scopes.add(f"group:{ns_id}")
        elif isinstance(ns_id, str) and ns_id.strip():
            scopes.add(f"group:{ns_id.strip()}")
    return frozenset(scopes)


def _is_project_inactive(project: Mapping[str, Any]) -> bool:
    if project.get("archived") is True:
        return True
    marked = project.get("marked_for_deletion_on") or project.get("marked_for_deletion_at")
    return bool(marked)


def _feature_access_level(
    project: Mapping[str, Any], field: str, *, enabled_flag: str | None = None
) -> str:
    if enabled_flag is not None and project.get(enabled_flag) is False:
        return "disabled"
    raw = project.get(field)
    if isinstance(raw, str) and raw in {"enabled", "private", "disabled"}:
        return raw
    return "enabled"


def is_indexable_repo_file(file_path: str) -> bool:
    """True when a repository blob path is a readable Markdown/docs/text file."""
    if not file_path or file_path.startswith("/") or ".." in file_path.split("/"):
        return False
    parts = file_path.split("/")
    if any(segment in _SKIP_DIRS for segment in parts[:-1]):
        return False
    filename = parts[-1]
    if not filename or filename.startswith("."):
        return False
    lower = filename.lower()
    if lower in _DOC_BASENAMES:
        return True
    dot = lower.rfind(".")
    if dot > 0:
        ext = lower[dot:]
        if ext in _DOC_EXTENSIONS:
            return True
    return False


def _decode_utf8_text(payload: bytes) -> str | None:
    """Decode UTF-8 text, rejecting NUL-byte binaries or invalid encodings."""
    if b"\x00" in payload:
        return None
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _format_notes(notes: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for note in notes:
        if note.get("system") is True:
            continue
        body = note.get("body")
        if not isinstance(body, str) or not body.strip():
            continue
        author = note.get("author")
        author_name = (
            author.get("name") or author.get("username") if isinstance(author, Mapping) else None
        )
        prefix = f"**{author_name}:** " if isinstance(author_name, str) and author_name else ""
        lines.append(f"{prefix}{body.strip()}")
    return "\n\n".join(lines)


def _effective_acl_context(ctx: AclMappingContext | None) -> AclMappingContext:
    if ctx is not None:
        return ctx
    return AclMappingContext(
        email_to_user_id=MappingProxyType({}),
        evaluated_at=datetime.fromtimestamp(0, tz=UTC),
    )


def _max_iso(current: str, candidate: datetime | None) -> str:
    if candidate is None:
        return current
    cand_iso = _format_iso_utc(candidate)
    return cand_iso if cand_iso > current else current


@dataclass(frozen=True, eq=False, repr=False)
class GitLabConnector:
    """Managed read-only GitLab connector (ADR-0019, Issue #1151)."""

    name = "gitlab"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise GitLab source config (INV-8)."""
        parsed = _parse_config(config)
        return {
            "projects": list(parsed.projects),
            "groups": list(parsed.groups),
            "include_repo_files": parsed.include_repo_files,
            "include_issues": parsed.include_issues,
            "include_merge_requests": parsed.include_merge_requests,
            "include_wiki": parsed.include_wiki,
            "include_notes": parsed.include_notes,
        }

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """GitLab OAuth 2.0 endpoints + pinned host set (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://gitlab.com/oauth/authorize",
            token_url="https://gitlab.com/oauth/token",
            scopes=("read_api",),
            client_id=get_settings().gitlab_oauth_client_id,
            client_secret=get_settings().gitlab_oauth_client_secret,
            allowed_hosts=("gitlab.com",),
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange GitLab identity probe (``GET /api/v4/user``)."""
        return await api.fetch_current_user_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed GitLab visibility + project/group role ACL mapper."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe (``GET /api/v4/user``); reports faults, never raises."""
        try:
            email = await api.fetch_current_user_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of configured projects & groups (ADR-0019 §3).

        Captures the per-project baseline timestamp **before** enumeration
        begins so the first incremental replay covers the enumeration window.
        """
        from app.core.config import get_settings

        cap = get_settings().gitlab_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = _effective_acl_context(run.acl_context)

        # 1. Capture baseline timestamp BEFORE enumeration begins.
        baseline_ts = _format_iso_utc(datetime.now(UTC))

        project_refs = await cls._resolve_target_project_refs(run.http, cfg)
        project_cursors: dict[str, _ProjectCursor] = {}
        docs: list[FetchedDoc] = []
        skipped = 0

        for project_ref in project_refs:
            project = await api.get_project(run.http, project_ref=project_ref)
            if project is None:  # pragma: no cover — allow_not_found is False here
                skipped += 1
                continue
            project_id = _project_id_str(project)
            if project_id is None:
                skipped += 1
                continue
            if _is_project_inactive(project):
                project_cursors[project_ref] = _ProjectCursor(
                    updated_after=baseline_ts,
                    project_id=project_id,
                )
                skipped += 1
                continue

            try:
                members = await cls._fetch_project_members(run.http, project_id=project_id)
            except _AclUnavailable:
                skipped += 1
                continue

            acl_fp = _acl_fingerprint(project, members)
            project_cursors[project_ref] = _ProjectCursor(
                updated_after=baseline_ts,
                acl_fingerprint=acl_fp,
                project_id=project_id,
            )

            proj_docs, proj_skipped = await cls._sync_project_full(
                run.http,
                project=project,
                project_id=project_id,
                project_ref=project_ref,
                members=members,
                cfg=cfg,
                ctx=ctx,
                cap=cap,
            )
            docs.extend(proj_docs)
            skipped += proj_skipped

        return FullSyncResult(
            docs=tuple(docs),
            baseline_cursor=_encode_cursor(project_cursors),
            skipped_count=skipped,
        )

    # --- incremental sync ----------------------------------------------------

    @classmethod
    async def fetch_changes(
        cls, source: Source, cursor: str, run: ConnectorRun
    ) -> AsyncIterator[SyncPage]:
        """Incremental per-project ``updated_after`` replay (ADR-0019 §3).

        Yields one :class:`SyncPage` per configured/discovered project so the
        framework commits mutations, ``stale_scope_ids``, and ``next_cursor``
        atomically. Handles:

        * deleted (404) or archived projects → ``stale_scope_ids`` invalidation;
        * project visibility or project/group member changes (ACL fingerprint
          drift) → ``stale_scope_ids`` + budget-bounded full project
          re-examination (``PageIntegrity.INCOMPLETE`` on enumeration error or
          budget exhaustion);
        * incremental issues, MRs, notes, wiki pages, and updated repo docs;
        * invalid/missing/HTTP-410 cursor → :class:`CursorExpiredError` before
          any page is yielded.
        """
        from app.core.config import get_settings

        cap = get_settings().gitlab_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = _effective_acl_context(run.acl_context)
        project_cursors = _decode_cursor(cursor, required_projects=cfg.projects)
        refetch_budget = _CASCADE_REFETCH_BUDGET

        target_refs = await cls._resolve_target_project_refs(run.http, cfg)
        # Include any previously synced group projects still tracked in cursor
        # so deletions/removals from a group are detected too.
        ordered_refs: list[str] = list(target_refs)
        for existing_ref in sorted(project_cursors):
            if existing_ref not in ordered_refs:
                ordered_refs.append(existing_ref)

        run_now_iso = _format_iso_utc(datetime.now(UTC))

        for project_ref in ordered_refs:
            prev_cursor = project_cursors.get(
                project_ref,
                _ProjectCursor(updated_after=run_now_iso),
            )
            project = await api.get_project(run.http, project_ref=project_ref, allow_not_found=True)

            # Deleted or archived project: stale-stamp its scope immediately.
            if project is None or _is_project_inactive(project):
                known_pid = (
                    _project_id_str(project) if project is not None else None
                ) or prev_cursor.project_id
                stale_scopes: set[str] = set()
                incomplete = False
                if known_pid is not None:
                    stale_scopes.add(f"project:{known_pid}")
                else:
                    incomplete = True
                project_cursors[project_ref] = _ProjectCursor(
                    updated_after=run_now_iso,
                    acl_fingerprint=None,
                    project_id=known_pid,
                )
                yield SyncPage(
                    upserts=(),
                    deleted_external_ids=frozenset(),
                    next_cursor=_encode_cursor(project_cursors),
                    stale_scope_ids=frozenset(stale_scopes),
                    integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
                )
                continue

            project_id = _project_id_str(project)
            if project_id is None:
                yield SyncPage(
                    upserts=(),
                    deleted_external_ids=frozenset(),
                    next_cursor=_encode_cursor(project_cursors),
                    stale_scope_ids=frozenset(),
                    integrity=PageIntegrity.INCOMPLETE,
                )
                continue

            scopes = _project_scope_ids(project, project_id)

            try:
                members = await cls._fetch_project_members(run.http, project_id=project_id)
            except _AclUnavailable:
                yield SyncPage(
                    upserts=(),
                    deleted_external_ids=frozenset(),
                    next_cursor=_encode_cursor(project_cursors),
                    stale_scope_ids=scopes,
                    integrity=PageIntegrity.INCOMPLETE,
                )
                continue

            current_fp = _acl_fingerprint(project, members)
            acl_changed = (
                prev_cursor.acl_fingerprint is not None
                and prev_cursor.acl_fingerprint != current_fp
            )

            upserts: list[FetchedDoc] = []
            deleted: set[str] = set()
            stale_scopes = set()
            incomplete = False
            high_water = prev_cursor.updated_after

            if acl_changed:
                # Project visibility or project/group membership changed:
                # GitLab does not bump updated_at on existing docs, so stamp
                # the project scope stale and re-examine under refetch budget.
                stale_scopes.update(scopes)
                try:
                    refetched, used = await cls._refetch_project_cascade(
                        run.http,
                        project=project,
                        project_id=project_id,
                        project_ref=project_ref,
                        members=members,
                        cfg=cfg,
                        ctx=ctx,
                        cap=cap,
                        budget=refetch_budget,
                    )
                    refetch_budget -= used
                    upserts.extend(refetched)
                    for doc in refetched:
                        high_water = _max_iso(high_water, doc.modified_at)
                except (_CascadeBudgetExceeded, ConnectorError):
                    incomplete = True
            else:
                (
                    inc_upserts,
                    inc_deleted,
                    inc_high_water,
                    inc_incomplete,
                ) = await cls._fetch_project_incremental(
                    run.http,
                    project=project,
                    project_id=project_id,
                    project_ref=project_ref,
                    members=members,
                    updated_after=prev_cursor.updated_after,
                    cfg=cfg,
                    ctx=ctx,
                    cap=cap,
                )
                upserts.extend(inc_upserts)
                deleted.update(inc_deleted)
                high_water = inc_high_water
                if inc_incomplete:
                    incomplete = True

            project_cursors[project_ref] = _ProjectCursor(
                updated_after=high_water,
                acl_fingerprint=current_fp,
                project_id=project_id,
            )
            yield SyncPage(
                upserts=tuple(upserts),
                deleted_external_ids=frozenset(deleted),
                next_cursor=_encode_cursor(project_cursors),
                stale_scope_ids=frozenset(stale_scopes),
                integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
            )

    # --- helpers -------------------------------------------------------------

    @classmethod
    async def _resolve_target_project_refs(
        cls, http: httpx.AsyncClient, cfg: _GitLabConfig
    ) -> list[str]:
        """Combine explicit ``cfg.projects`` with projects discovered from ``cfg.groups``."""
        seen: set[str] = set()
        refs: list[str] = []
        for project_ref in cfg.projects:
            if project_ref not in seen:
                seen.add(project_ref)
                refs.append(project_ref)

        for group_ref in cfg.groups:
            group_projects = await api.list_group_projects(http, group_ref=group_ref)
            for proj in group_projects:
                if _is_project_inactive(proj):
                    continue
                path = proj.get("path_with_namespace")
                pid = _project_id_str(proj)
                ref = path.strip() if isinstance(path, str) and path.strip() else pid
                if ref and ref not in seen:
                    seen.add(ref)
                    refs.append(ref)
        return refs

    @classmethod
    async def _fetch_project_members(
        cls, http: httpx.AsyncClient, *, project_id: str
    ) -> list[dict[str, object]]:
        """Fetch and normalize all direct + inherited project members with bounded retry."""
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                raw_members = await api.list_project_members(http, project_id=project_id)
                return api.normalize_project_members(raw_members)
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "gitlab.acl_fetch_failed",
                        project_id=project_id,
                        code=exc.code,
                    )
                    raise _AclUnavailable(project_id) from exc
        raise _AclUnavailable(project_id)  # pragma: no cover

    @classmethod
    def _build_acl(
        cls,
        *,
        project: Mapping[str, Any],
        members: list[dict[str, object]],
        resource_type: str,
        feature_access_level: str,
        confidential: bool,
        scopes: frozenset[str],
        ctx: AclMappingContext,
    ) -> SourceAcl:
        raw_acl: dict[str, object] = {
            "visibility": project.get("visibility"),
            "members": members,
            "resource_type": resource_type,
            "feature_access_level": feature_access_level,
            "confidential": confidential,
        }
        principals = cls.map_acl(raw_acl, ctx)
        return SourceAcl(principals=principals, scope_ids=scopes)

    @classmethod
    async def _sync_project_full(
        cls,
        http: httpx.AsyncClient,
        *,
        project: Mapping[str, Any],
        project_id: str,
        project_ref: str,
        members: list[dict[str, object]],
        cfg: _GitLabConfig,
        ctx: AclMappingContext,
        cap: int,
    ) -> tuple[list[FetchedDoc], int]:
        """Enumerate all enabled content types for one project."""
        docs: list[FetchedDoc] = []
        skipped = 0
        project_path = _project_path(project, project_ref)
        web_url = _project_web_url(project, project_path)
        scopes = _project_scope_ids(project, project_id)

        if cfg.include_repo_files:
            repo_docs, repo_skipped = await cls._fetch_repo_docs(
                http,
                project=project,
                project_id=project_id,
                project_path=project_path,
                web_url=web_url,
                members=members,
                scopes=scopes,
                ctx=ctx,
                cap=cap,
            )
            docs.extend(repo_docs)
            skipped += repo_skipped

        if cfg.include_issues:
            issue_docs, _, _, _ = await cls._fetch_issues_docs(
                http,
                project=project,
                project_id=project_id,
                project_path=project_path,
                web_url=web_url,
                members=members,
                scopes=scopes,
                cfg=cfg,
                ctx=ctx,
                updated_after=None,
            )
            docs.extend(issue_docs)

        if cfg.include_merge_requests:
            mr_docs, _, _, _ = await cls._fetch_mr_docs(
                http,
                project=project,
                project_id=project_id,
                project_path=project_path,
                web_url=web_url,
                members=members,
                scopes=scopes,
                cfg=cfg,
                ctx=ctx,
                updated_after=None,
            )
            docs.extend(mr_docs)

        if cfg.include_wiki:
            wiki_docs = await cls._fetch_wiki_docs(
                http,
                project=project,
                project_id=project_id,
                project_path=project_path,
                web_url=web_url,
                members=members,
                scopes=scopes,
                ctx=ctx,
            )
            docs.extend(wiki_docs)

        return docs, skipped

    @classmethod
    async def _refetch_project_cascade(
        cls,
        http: httpx.AsyncClient,
        *,
        project: Mapping[str, Any],
        project_id: str,
        project_ref: str,
        members: list[dict[str, object]],
        cfg: _GitLabConfig,
        ctx: AclMappingContext,
        cap: int,
        budget: int,
    ) -> tuple[list[FetchedDoc], int]:
        """Re-enumerate project items during an ACL cascade under ``budget``."""
        docs: list[FetchedDoc] = []
        used = 0
        project_path = _project_path(project, project_ref)
        web_url = _project_web_url(project, project_path)
        scopes = _project_scope_ids(project, project_id)

        def _consume(batch: list[FetchedDoc], current_used: int) -> int:
            for doc in batch:
                if current_used >= budget:
                    raise _CascadeBudgetExceeded(project_id)
                current_used += 1
                docs.append(doc)
            return current_used

        if cfg.include_issues:
            issue_docs, _, _, _ = await cls._fetch_issues_docs(
                http,
                project=project,
                project_id=project_id,
                project_path=project_path,
                web_url=web_url,
                members=members,
                scopes=scopes,
                cfg=cfg,
                ctx=ctx,
                updated_after=None,
                budget=budget - used,
            )
            used = _consume(issue_docs, used)

        if cfg.include_merge_requests:
            mr_docs, _, _, _ = await cls._fetch_mr_docs(
                http,
                project=project,
                project_id=project_id,
                project_path=project_path,
                web_url=web_url,
                members=members,
                scopes=scopes,
                cfg=cfg,
                ctx=ctx,
                updated_after=None,
                budget=budget - used,
            )
            used = _consume(mr_docs, used)

        if cfg.include_wiki:
            wiki_docs = await cls._fetch_wiki_docs(
                http,
                project=project,
                project_id=project_id,
                project_path=project_path,
                web_url=web_url,
                members=members,
                scopes=scopes,
                ctx=ctx,
            )
            used = _consume(wiki_docs, used)

        if cfg.include_repo_files:
            repo_docs, _ = await cls._fetch_repo_docs(
                http,
                project=project,
                project_id=project_id,
                project_path=project_path,
                web_url=web_url,
                members=members,
                scopes=scopes,
                ctx=ctx,
                cap=cap,
                budget=budget - used,
            )
            used = _consume(repo_docs, used)

        return docs, used

    @classmethod
    async def _fetch_project_incremental(
        cls,
        http: httpx.AsyncClient,
        *,
        project: Mapping[str, Any],
        project_id: str,
        project_ref: str,
        members: list[dict[str, object]],
        updated_after: str,
        cfg: _GitLabConfig,
        ctx: AclMappingContext,
        cap: int,
    ) -> tuple[list[FetchedDoc], set[str], str, bool]:
        """Fetch incremental changes for one project since ``updated_after``."""
        docs: list[FetchedDoc] = []
        deleted: set[str] = set()
        high_water = updated_after
        incomplete = False

        project_path = _project_path(project, project_ref)
        web_url = _project_web_url(project, project_path)
        scopes = _project_scope_ids(project, project_id)

        if cfg.include_issues:
            issue_docs, issue_del, issue_hw, issue_inc = await cls._fetch_issues_docs(
                http,
                project=project,
                project_id=project_id,
                project_path=project_path,
                web_url=web_url,
                members=members,
                scopes=scopes,
                cfg=cfg,
                ctx=ctx,
                updated_after=updated_after,
            )
            docs.extend(issue_docs)
            deleted.update(issue_del)
            if issue_hw > high_water:
                high_water = issue_hw
            if issue_inc:
                incomplete = True

        if cfg.include_merge_requests:
            mr_docs, mr_del, mr_hw, mr_inc = await cls._fetch_mr_docs(
                http,
                project=project,
                project_id=project_id,
                project_path=project_path,
                web_url=web_url,
                members=members,
                scopes=scopes,
                cfg=cfg,
                ctx=ctx,
                updated_after=updated_after,
            )
            docs.extend(mr_docs)
            deleted.update(mr_del)
            if mr_hw > high_water:
                high_water = mr_hw
            if mr_inc:
                incomplete = True

        if cfg.include_repo_files:
            repo_access = _feature_access_level(project, "repository_access_level")
            if repo_access != "disabled":
                default_branch = project.get("default_branch")
                ref = (
                    default_branch.strip()
                    if isinstance(default_branch, str) and default_branch.strip()
                    else "main"
                )
                commits = await api.list_repository_commits(
                    http, project_id=project_id, ref=ref, since=updated_after
                )
                if commits:
                    repo_docs, _ = await cls._fetch_repo_docs(
                        http,
                        project=project,
                        project_id=project_id,
                        project_path=project_path,
                        web_url=web_url,
                        members=members,
                        scopes=scopes,
                        ctx=ctx,
                        cap=cap,
                    )
                    docs.extend(repo_docs)
                    for commit in commits:
                        commit_dt = _parse_iso_utc(
                            commit.get("committed_date") or commit.get("created_at")
                        )
                        high_water = _max_iso(high_water, commit_dt)

        if cfg.include_wiki:
            last_activity = _parse_iso_utc(project.get("last_activity_at"))
            since_dt = _parse_iso_utc(updated_after)
            if last_activity is not None and (since_dt is None or last_activity > since_dt):
                wiki_docs = await cls._fetch_wiki_docs(
                    http,
                    project=project,
                    project_id=project_id,
                    project_path=project_path,
                    web_url=web_url,
                    members=members,
                    scopes=scopes,
                    ctx=ctx,
                )
                docs.extend(wiki_docs)
                high_water = _max_iso(high_water, last_activity)

        return docs, deleted, high_water, incomplete

    @classmethod
    async def _fetch_repo_docs(
        cls,
        http: httpx.AsyncClient,
        *,
        project: Mapping[str, Any],
        project_id: str,
        project_path: str,
        web_url: str,
        members: list[dict[str, object]],
        scopes: frozenset[str],
        ctx: AclMappingContext,
        cap: int,
        budget: int | None = None,
    ) -> tuple[list[FetchedDoc], int]:
        repo_access = _feature_access_level(project, "repository_access_level")
        if repo_access == "disabled":
            return [], 0
        default_branch = project.get("default_branch")
        ref = (
            default_branch.strip()
            if isinstance(default_branch, str) and default_branch.strip()
            else "main"
        )
        tree = await api.list_repository_tree(http, project_id=project_id, ref=ref)
        acl = cls._build_acl(
            project=project,
            members=members,
            resource_type="repository",
            feature_access_level=repo_access,
            confidential=False,
            scopes=scopes,
            ctx=ctx,
        )
        modified_at = _parse_iso_utc(project.get("last_activity_at"))
        docs: list[FetchedDoc] = []
        skipped = 0

        for entry in tree:
            if entry.get("type") != "blob":
                continue
            path = entry.get("path")
            if not isinstance(path, str) or not is_indexable_repo_file(path):
                continue
            if budget is not None and len(docs) >= budget:
                raise _CascadeBudgetExceeded(project_id)
            raw_bytes = await api.get_repository_file_raw(
                http,
                project_id=project_id,
                file_path=path,
                ref=ref,
                max_bytes=cap,
            )
            if raw_bytes is None:
                get_logger(__name__).info(
                    "gitlab.skip_oversize_or_missing_repo_file",
                    project_id=project_id,
                    path=path,
                )
                skipped += 1
                continue
            text = _decode_utf8_text(raw_bytes)
            if text is None:
                skipped += 1
                continue
            file_url = f"{web_url}/-/blob/{quote(ref, safe='/')}/{quote(path, safe='/')}"
            header = f"GitLab Project: {project_path} | Branch: {ref} | File: {path}"
            docs.append(
                FetchedDoc(
                    title=f"{project_path}: {path}",
                    text=f"{header}\n\n{text.strip()}" if text.strip() else header,
                    url=file_url,
                    external_id=f"project:{project_id}:file:{path}",
                    modified_at=modified_at,
                    acl=acl,
                    mime_type="text/plain",
                )
            )
        return docs, skipped

    @classmethod
    async def _fetch_issues_docs(
        cls,
        http: httpx.AsyncClient,
        *,
        project: Mapping[str, Any],
        project_id: str,
        project_path: str,
        web_url: str,
        members: list[dict[str, object]],
        scopes: frozenset[str],
        cfg: _GitLabConfig,
        ctx: AclMappingContext,
        updated_after: str | None,
        budget: int | None = None,
    ) -> tuple[list[FetchedDoc], set[str], str, bool]:
        issues_access = _feature_access_level(
            project, "issues_access_level", enabled_flag="issues_enabled"
        )
        if issues_access == "disabled":
            return [], set(), updated_after or "", False

        issues = await api.list_project_issues(
            http, project_id=project_id, updated_after=updated_after
        )
        docs: list[FetchedDoc] = []
        deleted: set[str] = set()
        high_water = updated_after or ""
        incomplete = False

        for issue in issues:
            iid = issue.get("iid")
            if iid is None or isinstance(iid, bool):
                incomplete = True
                continue
            iid_str = str(iid)
            ext_id = f"project:{project_id}:issue:{iid_str}"

            mod_dt = _parse_iso_utc(issue.get("updated_at") or issue.get("created_at"))
            high_water = _max_iso(high_water, mod_dt)

            state = issue.get("state")
            if issue.get("removed") is True or (
                isinstance(state, str) and state in _DELETED_STATES
            ):
                deleted.add(ext_id)
                continue

            raw_title = issue.get("title")
            description = issue.get("description")
            if raw_title is None and description is None and mod_dt is None:
                incomplete = True
                continue

            if budget is not None and len(docs) >= budget:
                raise _CascadeBudgetExceeded(project_id)

            title = (
                raw_title.strip()
                if isinstance(raw_title, str) and raw_title.strip()
                else f"Issue #{iid_str}"
            )
            confidential = bool(issue.get("confidential") is True)
            acl = cls._build_acl(
                project=project,
                members=members,
                resource_type="confidential_issue" if confidential else "issue",
                feature_access_level=issues_access,
                confidential=confidential,
                scopes=scopes,
                ctx=ctx,
            )

            sections = [
                f"GitLab Project: {project_path} | Issue #{iid_str} | State: {state or 'opened'}",
                f"# {title}",
            ]
            labels = issue.get("labels")
            if isinstance(labels, list) and labels:
                label_text = ", ".join(str(lbl) for lbl in labels if isinstance(lbl, str))
                if label_text:
                    sections.append(f"Labels: {label_text}")
            if isinstance(description, str) and description.strip():
                sections.append(description.strip())

            if cfg.include_notes:
                notes = await api.list_issue_notes(http, project_id=project_id, issue_iid=iid_str)
                notes_text = _format_notes(notes)
                if notes_text:
                    sections.append(f"## Notes\n\n{notes_text}")

            issue_url = issue.get("web_url")
            deep_link = (
                issue_url
                if isinstance(issue_url, str) and issue_url.startswith("https://")
                else f"{web_url}/-/issues/{quote(iid_str, safe='')}"
            )
            docs.append(
                FetchedDoc(
                    title=f"{project_path} #{iid_str}: {title}",
                    text="\n\n".join(sections),
                    url=deep_link,
                    external_id=ext_id,
                    modified_at=mod_dt,
                    acl=acl,
                    mime_type="text/plain",
                )
            )
        return docs, deleted, high_water, incomplete

    @classmethod
    async def _fetch_mr_docs(
        cls,
        http: httpx.AsyncClient,
        *,
        project: Mapping[str, Any],
        project_id: str,
        project_path: str,
        web_url: str,
        members: list[dict[str, object]],
        scopes: frozenset[str],
        cfg: _GitLabConfig,
        ctx: AclMappingContext,
        updated_after: str | None,
        budget: int | None = None,
    ) -> tuple[list[FetchedDoc], set[str], str, bool]:
        mr_access = _feature_access_level(
            project, "merge_requests_access_level", enabled_flag="merge_requests_enabled"
        )
        if mr_access == "disabled":
            return [], set(), updated_after or "", False

        mrs = await api.list_project_merge_requests(
            http, project_id=project_id, updated_after=updated_after
        )
        acl = cls._build_acl(
            project=project,
            members=members,
            resource_type="merge_request",
            feature_access_level=mr_access,
            confidential=False,
            scopes=scopes,
            ctx=ctx,
        )
        docs: list[FetchedDoc] = []
        deleted: set[str] = set()
        high_water = updated_after or ""
        incomplete = False

        for mr in mrs:
            iid = mr.get("iid")
            if iid is None or isinstance(iid, bool):
                incomplete = True
                continue
            iid_str = str(iid)
            ext_id = f"project:{project_id}:mr:{iid_str}"

            mod_dt = _parse_iso_utc(mr.get("updated_at") or mr.get("created_at"))
            high_water = _max_iso(high_water, mod_dt)

            state = mr.get("state")
            if mr.get("removed") is True or (isinstance(state, str) and state in _DELETED_STATES):
                deleted.add(ext_id)
                continue

            raw_title = mr.get("title")
            description = mr.get("description")
            if raw_title is None and description is None and mod_dt is None:
                incomplete = True
                continue

            if budget is not None and len(docs) >= budget:
                raise _CascadeBudgetExceeded(project_id)

            title = (
                raw_title.strip()
                if isinstance(raw_title, str) and raw_title.strip()
                else f"Merge Request !{iid_str}"
            )
            source_branch = mr.get("source_branch")
            target_branch = mr.get("target_branch")
            branch_info = (
                f" | {source_branch} -> {target_branch}"
                if isinstance(source_branch, str) and isinstance(target_branch, str)
                else ""
            )
            mr_header = (
                f"GitLab Project: {project_path} | MR !{iid_str} | "
                f"State: {state or 'opened'}{branch_info}"
            )
            sections = [mr_header, f"# {title}"]
            if isinstance(description, str) and description.strip():
                sections.append(description.strip())

            if cfg.include_notes:
                notes = await api.list_merge_request_notes(
                    http, project_id=project_id, mr_iid=iid_str
                )
                notes_text = _format_notes(notes)
                if notes_text:
                    sections.append(f"## Notes\n\n{notes_text}")

            mr_url = mr.get("web_url")
            deep_link = (
                mr_url
                if isinstance(mr_url, str) and mr_url.startswith("https://")
                else f"{web_url}/-/merge_requests/{quote(iid_str, safe='')}"
            )
            docs.append(
                FetchedDoc(
                    title=f"{project_path} !{iid_str}: {title}",
                    text="\n\n".join(sections),
                    url=deep_link,
                    external_id=ext_id,
                    modified_at=mod_dt,
                    acl=acl,
                    mime_type="text/plain",
                )
            )
        return docs, deleted, high_water, incomplete

    @classmethod
    async def _fetch_wiki_docs(
        cls,
        http: httpx.AsyncClient,
        *,
        project: Mapping[str, Any],
        project_id: str,
        project_path: str,
        web_url: str,
        members: list[dict[str, object]],
        scopes: frozenset[str],
        ctx: AclMappingContext,
    ) -> list[FetchedDoc]:
        wiki_access = _feature_access_level(
            project, "wiki_access_level", enabled_flag="wiki_enabled"
        )
        if wiki_access == "disabled":
            return []

        wikis = await api.list_project_wikis(http, project_id=project_id)
        acl = cls._build_acl(
            project=project,
            members=members,
            resource_type="wiki",
            feature_access_level=wiki_access,
            confidential=False,
            scopes=scopes,
            ctx=ctx,
        )
        fallback_dt = _parse_iso_utc(project.get("last_activity_at"))
        docs: list[FetchedDoc] = []

        for wiki in wikis:
            slug = wiki.get("slug")
            if not isinstance(slug, str) or not slug.strip():
                continue
            slug = slug.strip()
            raw_title = wiki.get("title")
            title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else slug
            content = wiki.get("content")
            body = content.strip() if isinstance(content, str) else ""
            header = f"GitLab Project: {project_path} | Wiki: {title}"
            wiki_url = wiki.get("web_url")
            deep_link = (
                wiki_url
                if isinstance(wiki_url, str) and wiki_url.startswith("https://")
                else f"{web_url}/-/wikis/{quote(slug, safe='/')}"
            )
            docs.append(
                FetchedDoc(
                    title=f"{project_path} Wiki: {title}",
                    text=f"{header}\n\n# {title}\n\n{body}" if body else f"{header}\n\n# {title}",
                    url=deep_link,
                    external_id=f"project:{project_id}:wiki:{slug}",
                    modified_at=_parse_iso_utc(wiki.get("updated_at")) or fallback_dt,
                    acl=acl,
                    mime_type="text/plain",
                )
            )
        return docs


__all__ = ("GitLabConnector", "is_indexable_repo_file")
