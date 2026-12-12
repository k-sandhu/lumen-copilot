"""Managed Jira Cloud connector — read-only sync, JQL incremental replay & ACL mirror.

Issue #1128, ADR-0019 §2/§3/§4/§5. The single module boundary that talks to
Atlassian Jira Cloud (ADR-0004): plain ``httpx`` against Jira Cloud REST API v3
over the framework-supplied guarded, authenticated ``run.http`` — no vendor SDK,
no vault/DB access, no retained module state.

Capabilities (auto-discovered off :class:`JiraConnector`):

* ``oauth_spec()`` — Atlassian OAuth 2.0 (3LO) endpoints and pinned host set
  (``auth.atlassian.com``, ``api.atlassian.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe (``/me``);
* ``sync(source, run)`` — full enumeration of configured Jira projects, issues,
  descriptions (ADF/plain text), comments, custom/key metadata, deep links,
  and mirrored project + issue-security ACLs; captures per-project JQL cursor
  baseline before enumeration;
* ``fetch_changes(source, cursor, run)`` — per-project incremental sync via
  JQL ``updated >= ...``, deleted-issue detection via ID reconciliation, and
  active container-cascade invalidation (``stale_scope_ids`` / ``INCOMPLETE``)
  when a project's permission or issue-security scheme changes;
* ``map_acl(raw, ctx)`` — pure, fail-closed intersection of Jira project browse
  permissions and issue-level security schemes (:mod:`app.connectors.jira.acl`).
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
from urllib.parse import urlsplit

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
from app.connectors.jira import api
from app.connectors.jira.acl import BROWSE_PERMISSIONS
from app.connectors.jira.acl import map_acl as _map_acl_impl
from app.connectors.oauth import OAuthSpec
from app.core.logging import get_logger
from app.domain.entities import Source

_CLOUD_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_PROJECT_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")

# Version tag inside serialized JSON cursors.
_CURSOR_VERSION = 1

# Bounded per-run cascade re-examination budget (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Upper bound on ADF recursive extraction depth.
_MAX_ADF_DEPTH = 32

# Fields requested per Jira issue during full and incremental syncs.
_ISSUE_FIELDS = "*navigable,comment,description,security"

# Standard fields already formatted explicitly; skip repeating them under custom fields.
_STANDARD_FIELD_KEYS = frozenset(
    {
        "summary",
        "description",
        "status",
        "priority",
        "issuetype",
        "assignee",
        "reporter",
        "labels",
        "parent",
        "security",
        "created",
        "updated",
        "comment",
        "project",
    }
)


@dataclass(frozen=True, slots=True)
class _JiraConfig:
    cloud_id: str
    site_url: str | None
    project_keys: tuple[str, ...] | None


@dataclass(frozen=True, slots=True)
class _ProjectCursor:
    updated_at: str
    issue_ids: tuple[str, ...]
    acl_fingerprint: str | None


@dataclass(frozen=True, slots=True)
class _ProjectAclBundle:
    """Resolved per-run project browse grants and issue-security level map."""

    project_key: str
    project_id: str | None
    lead_email: str | None
    lead_active: bool
    browse_grants: tuple[dict[str, object], ...]
    security_levels: Mapping[str, tuple[dict[str, Any], ...]]
    security_scheme_loaded: bool
    fingerprint: str


@dataclass(slots=True)
class _RunCache:
    """Call-local memo for user and project-role lookups within a single sync run."""

    users: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    roles: dict[tuple[str, str], dict[str, Any] | None] = field(default_factory=dict)


class _AclUnavailable(Exception):
    """Module-private control flow: an issue's effective ACL could not be proved."""


def _parse_config(config: Mapping[str, object]) -> _JiraConfig:
    """Validate and parse a Jira source config into a typed value."""
    raw_cloud = config.get("cloud_id")
    if not isinstance(raw_cloud, str):
        raise ConnectorConfigError("jira config requires string cloud_id", code="invalid_config")
    cloud_id = raw_cloud.strip()
    if not cloud_id or ".." in cloud_id or not _CLOUD_ID_RE.match(cloud_id):
        raise ConnectorConfigError(
            "jira cloud_id must be an alphanumeric/hyphen identifier", code="invalid_config"
        )

    site_url: str | None = None
    raw_site = config.get("site_url")
    if raw_site is not None:
        if not isinstance(raw_site, str):
            raise ConnectorConfigError("jira site_url must be a string", code="invalid_config")
        cleaned = raw_site.strip().rstrip("/")
        parsed = urlsplit(cleaned)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or "@" in parsed.netloc
            or parsed.query
            or parsed.fragment
        ):
            raise ConnectorConfigError(
                "jira site_url must be an https:// origin without credentials or query",
                code="invalid_config",
            )
        site_url = cleaned

    project_keys: tuple[str, ...] | None = None
    raw_keys = config.get("project_keys")
    if raw_keys is not None:
        if not isinstance(raw_keys, list) or not raw_keys:
            raise ConnectorConfigError(
                "jira project_keys must be a non-empty list of project keys",
                code="invalid_config",
            )
        normalized: list[str] = []
        seen: set[str] = set()
        for item in raw_keys:
            if not isinstance(item, str):
                raise ConnectorConfigError(
                    "jira project_keys entries must be strings", code="invalid_config"
                )
            key = item.strip().upper()
            if not _PROJECT_KEY_RE.match(key):
                raise ConnectorConfigError(
                    f"invalid jira project key {item!r}", code="invalid_config"
                )
            if key not in seen:
                seen.add(key)
                normalized.append(key)
        project_keys = tuple(normalized)

    return _JiraConfig(cloud_id=cloud_id, site_url=site_url, project_keys=project_keys)


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    normalized = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_jql_timestamp(iso_ts: str) -> str:
    """Convert an ISO-8601 UTC timestamp to Jira JQL's ``YYYY-MM-DD HH:MM``."""
    parsed = _parse_timestamp(iso_ts)
    if parsed is None:
        raise CursorExpiredError("jira cursor carries an unparseable timestamp")
    return parsed.astimezone(UTC).strftime("%Y-%m-%d %H:%M")


def _encode_cursor(projects: Mapping[str, _ProjectCursor]) -> str:
    payload = {
        "v": _CURSOR_VERSION,
        "projects": {
            key: {
                "updated_at": entry.updated_at,
                "issue_ids": list(entry.issue_ids),
                "acl_fingerprint": entry.acl_fingerprint,
            }
            for key, entry in sorted(projects.items())
        },
    }
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _decode_cursor(cursor: str) -> dict[str, _ProjectCursor]:
    """Decode and validate a serialized Jira sync cursor; fail via CursorExpiredError."""
    try:
        data = json.loads(cursor)
    except (TypeError, ValueError) as exc:
        raise CursorExpiredError("jira sync cursor is malformed") from exc
    if not isinstance(data, dict) or data.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("jira sync cursor version is unsupported")
    raw_projects = data.get("projects")
    if not isinstance(raw_projects, dict):
        raise CursorExpiredError("jira sync cursor is missing projects map")
    result: dict[str, _ProjectCursor] = {}
    for key, raw_entry in raw_projects.items():
        if not isinstance(key, str) or not _PROJECT_KEY_RE.match(key):
            raise CursorExpiredError("jira sync cursor contains an invalid project key")
        if not isinstance(raw_entry, dict):
            raise CursorExpiredError("jira sync cursor project entry is malformed")
        updated_at = raw_entry.get("updated_at")
        if not isinstance(updated_at, str) or _parse_timestamp(updated_at) is None:
            raise CursorExpiredError("jira sync cursor has an invalid updated_at timestamp")
        raw_ids = raw_entry.get("issue_ids", [])
        if not isinstance(raw_ids, list) or not all(isinstance(i, str) and i for i in raw_ids):
            raise CursorExpiredError("jira sync cursor has malformed issue_ids")
        fingerprint = raw_entry.get("acl_fingerprint")
        if fingerprint is not None and not isinstance(fingerprint, str):
            raise CursorExpiredError("jira sync cursor has malformed acl_fingerprint")
        result[key] = _ProjectCursor(
            updated_at=updated_at,
            issue_ids=tuple(sorted(set(raw_ids))),
            acl_fingerprint=fingerprint,
        )
    return result


def _extract_adf_text(node: object, *, depth: int = 0) -> str:
    """Convert Atlassian Document Format (ADF) JSON or plain text into readable text."""
    if node is None or depth > _MAX_ADF_DEPTH:
        return ""
    if isinstance(node, str):
        return node
    if not isinstance(node, Mapping):
        return ""
    node_type = node.get("type")
    if node_type == "text":
        text = node.get("text")
        return text if isinstance(text, str) else ""
    if node_type == "hardBreak":
        return "\n"
    if node_type in {"mention", "emoji", "status"}:
        attrs = node.get("attrs")
        if isinstance(attrs, Mapping):
            label = attrs.get("text") or attrs.get("shortName") or ""
            return str(label) if label else ""
        return ""
    if node_type == "inlineCard":
        attrs = node.get("attrs")
        if isinstance(attrs, Mapping) and isinstance(attrs.get("url"), str):
            return str(attrs["url"])
        return ""

    children = node.get("content")
    if not isinstance(children, list):
        return ""
    parts = [_extract_adf_text(child, depth=depth + 1) for child in children]
    non_empty = [part for part in parts if part]
    if node_type in {
        "doc",
        "blockquote",
        "bulletList",
        "orderedList",
        "listItem",
        "panel",
        "table",
    }:
        return "\n".join(non_empty)
    if node_type == "tableRow":
        return " | ".join(non_empty)
    if node_type in {"paragraph", "heading", "codeBlock"}:
        return "".join(parts)
    return " ".join(non_empty)


def _format_custom_value(value: object) -> str | None:
    """Render a Jira custom field value concisely, or ``None`` if empty."""
    if value is None or value == "" or value == []:
        return None
    if isinstance(value, bool | int | float):
        return str(value)
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    if isinstance(value, Mapping):
        if value.get("type") == "doc":
            extracted = _extract_adf_text(value).strip()
            return extracted or None
        for key in ("name", "value", "displayName", "key"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return None
    if isinstance(value, list):
        rendered = [item for entry in value if (item := _format_custom_value(entry)) is not None]
        return ", ".join(rendered) if rendered else None
    return None


def _user_email_and_active(user_obj: object) -> tuple[str | None, bool]:
    if not isinstance(user_obj, Mapping):
        return None, True
    email = user_obj.get("emailAddress")
    active = user_obj.get("active") is not False
    return (email if isinstance(email, str) and email else None), active


def _issue_deep_link(cfg: _JiraConfig, issue_key: str) -> str:
    if cfg.site_url is not None:
        return f"{cfg.site_url}/browse/{issue_key}"
    return f"{api.ATLASSIAN_API_BASE}/ex/jira/{cfg.cloud_id}/browse/{issue_key}"


def _acl_fingerprint(
    browse_grants: tuple[dict[str, object], ...],
    security_levels: Mapping[str, tuple[dict[str, Any], ...]],
) -> str:
    canonical = json.dumps(
        {
            "grants": list(browse_grants),
            "security_levels": {
                level_id: list(members) for level_id, members in sorted(security_levels.items())
            },
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, eq=False, repr=False)
class JiraConnector:
    """Managed read-only Jira Cloud connector (issue #1128, ADR-0019)."""

    name = "jira"

    # --- config + OAuth capability -------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate and normalize the Jira Cloud source config (INV-8)."""
        parsed = _parse_config(config)
        normalized: dict[str, object] = {"cloud_id": parsed.cloud_id}
        if parsed.site_url is not None:
            normalized["site_url"] = parsed.site_url
        if parsed.project_keys is not None:
            normalized["project_keys"] = list(parsed.project_keys)
        return normalized

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Atlassian OAuth 2.0 (3LO) endpoints + pinned host allowlist."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://auth.atlassian.com/authorize",
            token_url="https://auth.atlassian.com/oauth/token",
            scopes=("read:jira-work", "read:jira-user", "read:me", "offline_access"),
            client_id=get_settings().jira_oauth_client_id,
            client_secret=get_settings().jira_oauth_client_secret,
            allowed_hosts=("auth.atlassian.com", "api.atlassian.com"),
            extra_authorize_params={
                "audience": "api.atlassian.com",
                "prompt": "consent",
            },
            token_request_format="json",
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Provider-verified Atlassian account email via ``/me``."""
        return await api.fetch_account_email(http)

    # --- ACL capability (pure) -----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed project-browse ∩ issue-security ACL mapper."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Bounded token and Jira Cloud site validity probe (``/myself``)."""
        try:
            cfg = _parse_config(source.config)
            profile = await api.fetch_myself(run.http, cfg.cloud_id)
        except Exception as exc:  # noqa: BLE001 — health probes report faults, never raise
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        email = profile.get("emailAddress")
        display = profile.get("displayName")
        detail = email if isinstance(email, str) and email else (str(display) if display else None)
        return ConnectorHealth(healthy=True, detail=detail)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of configured Jira Cloud projects and issues."""
        cfg = _parse_config(source.config)
        sync_started = _format_iso_utc(datetime.now(UTC))
        cache = _RunCache()

        projects = await cls._resolve_projects(run.http, cfg)
        docs: list[FetchedDoc] = []
        skipped = 0
        project_cursors: dict[str, _ProjectCursor] = {}

        for project in projects:
            project_key = str(project["key"]).upper()
            try:
                acl_bundle = await cls._load_project_acl(run.http, cfg.cloud_id, project, cache)
            except _AclUnavailable:
                get_logger(__name__).warning("jira.project_acl_unavailable", project=project_key)
                skipped += 1
                continue

            jql = f'project = "{project_key}" ORDER BY updated ASC'
            issues, _ = await api.search_issues(
                run.http, cfg.cloud_id, jql=jql, fields=_ISSUE_FIELDS
            )
            seen_ids: list[str] = []
            max_updated: datetime | None = None
            for issue in issues:
                issue_id = issue.get("id")
                if not isinstance(issue_id, str) or not issue_id:
                    skipped += 1
                    continue
                seen_ids.append(issue_id)
                try:
                    doc = await cls._build_doc(
                        run.http,
                        cfg,
                        issue,
                        acl_bundle=acl_bundle,
                        ctx=run.acl_context,
                        cache=cache,
                    )
                except _AclUnavailable:
                    skipped += 1
                    continue
                if doc is None:
                    skipped += 1
                    continue
                if doc.modified_at is not None and (
                    max_updated is None or doc.modified_at > max_updated
                ):
                    max_updated = doc.modified_at
                docs.append(doc)

            project_cursors[project_key] = _ProjectCursor(
                updated_at=(
                    _format_iso_utc(max_updated) if max_updated is not None else sync_started
                ),
                issue_ids=tuple(sorted(set(seen_ids))),
                acl_fingerprint=acl_bundle.fingerprint,
            )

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
        """Incremental per-project JQL sync with deletion detection and ACL cascade."""
        cfg = _parse_config(source.config)
        # Validate cursor BEFORE any I/O or page yield (ADR-0019 §3).
        prev_cursors = _decode_cursor(cursor)
        now_iso = _format_iso_utc(datetime.now(UTC))
        cache = _RunCache()

        projects = await cls._resolve_projects(run.http, cfg)
        projects_by_key = {str(p["key"]).upper(): p for p in projects}

        upserts: list[FetchedDoc] = []
        deleted: set[str] = set()
        stale_scopes: set[str] = set()
        incomplete = False
        next_cursors: dict[str, _ProjectCursor] = {}
        refetch_budget = _CASCADE_REFETCH_BUDGET

        # Projects that vanished from visible scope → delete all previously indexed issues.
        for old_key, old_state in prev_cursors.items():
            if old_key not in projects_by_key:
                deleted.update(old_state.issue_ids)

        for project_key, project in sorted(projects_by_key.items()):
            prev_state = prev_cursors.get(project_key)
            scope_id = f"project:{project_key}"

            try:
                acl_bundle = await cls._load_project_acl(run.http, cfg.cloud_id, project, cache)
            except _AclUnavailable:
                stale_scopes.add(scope_id)
                incomplete = True
                if prev_state is not None:
                    next_cursors[project_key] = prev_state
                continue

            acl_changed = (
                prev_state is not None
                and prev_state.acl_fingerprint is not None
                and acl_bundle.fingerprint != prev_state.acl_fingerprint
            )

            if acl_changed and prev_state is not None:
                # Active container-cascade invalidation (ADR-0019 §3):
                # immediately stale-stamp the project scope, then re-examine
                # descendants within budget.
                stale_scopes.add(scope_id)
                (
                    refetched,
                    used,
                    current_ids,
                    max_updated,
                    cascade_ok,
                ) = await cls._refetch_project_cascade(
                    run.http,
                    cfg,
                    project_key=project_key,
                    acl_bundle=acl_bundle,
                    ctx=run.acl_context,
                    cache=cache,
                    budget=refetch_budget,
                )
                refetch_budget -= used
                upserts.extend(refetched)
                if not cascade_ok:
                    incomplete = True
                    next_cursors[project_key] = prev_state
                    continue
                deleted.update(set(prev_state.issue_ids) - current_ids)
                next_cursors[project_key] = _ProjectCursor(
                    updated_at=max_updated or prev_state.updated_at,
                    issue_ids=tuple(sorted(current_ids)),
                    acl_fingerprint=acl_bundle.fingerprint,
                )
                continue

            # Normal incremental JQL query for updated issues in this project.
            if prev_state is not None:
                jql_since = _format_jql_timestamp(prev_state.updated_at)
                jql = f'project = "{project_key}" AND updated >= "{jql_since}" ORDER BY updated ASC'
            else:
                jql = f'project = "{project_key}" ORDER BY updated ASC'

            changed_issues, _ = await api.search_issues(
                run.http, cfg.cloud_id, jql=jql, fields=_ISSUE_FIELDS
            )
            max_updated_dt = _parse_timestamp(prev_state.updated_at) if prev_state else None
            seen_changed_ids: set[str] = set()
            for issue in changed_issues:
                issue_id = issue.get("id")
                if not isinstance(issue_id, str) or not issue_id:
                    incomplete = True
                    continue
                seen_changed_ids.add(issue_id)
                try:
                    doc = await cls._build_doc(
                        run.http,
                        cfg,
                        issue,
                        acl_bundle=acl_bundle,
                        ctx=run.acl_context,
                        cache=cache,
                    )
                except _AclUnavailable:
                    incomplete = True
                    continue
                if doc is None:
                    incomplete = True
                    continue
                if doc.modified_at is not None and (
                    max_updated_dt is None or doc.modified_at > max_updated_dt
                ):
                    max_updated_dt = doc.modified_at
                upserts.append(doc)

            # Reconcile deleted issues via lightweight ID-only JQL scan.
            id_entries, _ = await api.search_issues(
                run.http,
                cfg.cloud_id,
                jql=f'project = "{project_key}"',
                fields="id",
            )
            current_ids = {
                str(entry["id"])
                for entry in id_entries
                if isinstance(entry.get("id"), str) and entry["id"]
            } | seen_changed_ids
            if prev_state is not None:
                deleted.update(set(prev_state.issue_ids) - current_ids)

            next_cursors[project_key] = _ProjectCursor(
                updated_at=(
                    _format_iso_utc(max_updated_dt)
                    if max_updated_dt is not None
                    else (prev_state.updated_at if prev_state is not None else now_iso)
                ),
                issue_ids=tuple(sorted(current_ids)),
                acl_fingerprint=acl_bundle.fingerprint,
            )

        yield SyncPage(
            upserts=tuple(upserts),
            deleted_external_ids=frozenset(deleted),
            next_cursor=_encode_cursor(next_cursors),
            stale_scope_ids=frozenset(stale_scopes),
            integrity=PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE,
        )

    # --- internal helpers ----------------------------------------------------

    @classmethod
    async def _resolve_projects(
        cls, http: httpx.AsyncClient, cfg: _JiraConfig
    ) -> list[dict[str, Any]]:
        all_projects = await api.list_projects(http, cfg.cloud_id)
        valid = [p for p in all_projects if isinstance(p.get("key"), str) and p["key"]]
        if cfg.project_keys is None:
            return sorted(valid, key=lambda p: str(p["key"]).upper())
        wanted = set(cfg.project_keys)
        return sorted(
            (p for p in valid if str(p["key"]).upper() in wanted),
            key=lambda p: str(p["key"]).upper(),
        )

    @classmethod
    async def _resolve_user_entry(
        cls,
        http: httpx.AsyncClient,
        cloud_id: str,
        user_obj: object,
        account_id: object,
        cache: _RunCache,
    ) -> tuple[str | None, bool]:
        email, active = _user_email_and_active(user_obj)
        if email is not None:
            return email, active
        if not isinstance(account_id, str) or not account_id:
            return None, active
        if account_id not in cache.users:
            try:
                cache.users[account_id] = await api.get_user(http, cloud_id, account_id)
            except ConnectorError:
                cache.users[account_id] = None
        return _user_email_and_active(cache.users[account_id])

    @classmethod
    async def _expand_project_role(
        cls,
        http: httpx.AsyncClient,
        cloud_id: str,
        project_key: str,
        role_id: str,
        cache: _RunCache,
        *,
        permission: str | None,
    ) -> list[dict[str, object]]:
        """Expand a Jira project role into individual user/group grant entries."""
        cache_key = (project_key, role_id)
        if cache_key not in cache.roles:
            try:
                cache.roles[cache_key] = await api.get_project_role(
                    http, cloud_id, project_key, role_id
                )
            except ConnectorError:
                cache.roles[cache_key] = None
        role_data = cache.roles[cache_key]
        if role_data is None:
            # Unreadable role fails closed as an unexpanded projectRole entry.
            entry: dict[str, object] = {"type": "projectRole", "parameter": role_id}
            if permission is not None:
                entry["permission"] = permission
            return [entry]

        actors = role_data.get("actors")
        if not isinstance(actors, list):
            return []
        expanded: list[dict[str, object]] = []
        for actor in actors:
            if not isinstance(actor, Mapping):
                continue
            actor_type = actor.get("type")
            if actor_type == "atlassian-user-role-actor":
                actor_user = actor.get("actorUser")
                account_id = (
                    actor_user.get("accountId") if isinstance(actor_user, Mapping) else None
                )
                email, active = await cls._resolve_user_entry(
                    http, cloud_id, actor_user, account_id, cache
                )
                if email is None:
                    # Also check top-level emailAddress on actor payload if present.
                    email, active = _user_email_and_active(actor)
                if email is not None:
                    grant: dict[str, object] = {
                        "type": "user",
                        "emailAddress": email,
                        "active": active,
                    }
                    if permission is not None:
                        grant["permission"] = permission
                    expanded.append(grant)
            elif actor_type == "atlassian-group-role-actor":
                # Unexpanded Jira group — explicitly preserved so map_acl fails closed.
                group_entry: dict[str, object] = {
                    "type": "group",
                    "name": str(actor.get("name") or actor.get("displayName") or ""),
                }
                if permission is not None:
                    group_entry["permission"] = permission
                expanded.append(group_entry)
            else:
                unknown_entry: dict[str, object] = {"type": str(actor_type or "unknown")}
                if permission is not None:
                    unknown_entry["permission"] = permission
                expanded.append(unknown_entry)
        return expanded

    @classmethod
    async def _load_project_acl(
        cls,
        http: httpx.AsyncClient,
        cloud_id: str,
        project: Mapping[str, Any],
        cache: _RunCache,
    ) -> _ProjectAclBundle:
        """Load project browse permission scheme + issue-level security scheme."""
        project_key = str(project["key"]).upper()
        project_id = str(project["id"]) if project.get("id") is not None else None
        lead_obj = project.get("lead")
        lead_account = lead_obj.get("accountId") if isinstance(lead_obj, Mapping) else None
        lead_email, lead_active = await cls._resolve_user_entry(
            http, cloud_id, lead_obj, lead_account, cache
        )

        try:
            scheme = await api.get_project_permission_scheme(http, cloud_id, project_key)
        except ConnectorError as exc:
            raise _AclUnavailable(project_key) from exc

        raw_perms = scheme.get("permissions")
        if not isinstance(raw_perms, list):
            raise _AclUnavailable(project_key)

        browse_grants: list[dict[str, object]] = []
        for perm_entry in raw_perms:
            if not isinstance(perm_entry, Mapping):
                continue
            perm_name = perm_entry.get("permission")
            if not isinstance(perm_name, str) or perm_name not in BROWSE_PERMISSIONS:
                continue
            holder = perm_entry.get("holder")
            if not isinstance(holder, Mapping):
                continue
            holder_type = holder.get("type")
            if holder_type == "anyone":
                browse_grants.append({"permission": perm_name, "type": "anyone"})
            elif holder_type == "user":
                user_obj = holder.get("user")
                param = holder.get("parameter") or holder.get("value")
                account_id = (
                    user_obj.get("accountId")
                    if isinstance(user_obj, Mapping) and user_obj.get("accountId")
                    else param
                )
                email, active = await cls._resolve_user_entry(
                    http, cloud_id, user_obj, account_id, cache
                )
                if email is not None:
                    browse_grants.append(
                        {
                            "permission": perm_name,
                            "type": "user",
                            "emailAddress": email,
                            "active": active,
                        }
                    )
            elif holder_type == "projectLead":
                if lead_email is not None:
                    browse_grants.append(
                        {
                            "permission": perm_name,
                            "type": "user",
                            "emailAddress": lead_email,
                            "active": lead_active,
                        }
                    )
            elif holder_type == "projectRole":
                role_obj = holder.get("projectRole")
                role_id = (
                    str(role_obj["id"])
                    if isinstance(role_obj, Mapping) and role_obj.get("id") is not None
                    else (str(holder.get("parameter") or holder.get("value") or ""))
                )
                if role_id:
                    expanded = await cls._expand_project_role(
                        http, cloud_id, project_key, role_id, cache, permission=perm_name
                    )
                    browse_grants.extend(expanded)
                else:
                    browse_grants.append({"permission": perm_name, "type": "projectRole"})
            elif isinstance(holder_type, str) and holder_type:
                browse_grants.append({"permission": perm_name, "type": holder_type})

        # Load optional project issue-level security scheme.
        security_levels: dict[str, list[dict[str, Any]]] = {}
        security_scheme_loaded = True
        try:
            sec_scheme = await api.get_project_issue_security_scheme(http, cloud_id, project_key)
        except ConnectorError:
            # Cannot tell whether a security scheme exists; fail closed if any issue has security.
            sec_scheme = None
            security_scheme_loaded = False

        if isinstance(sec_scheme, Mapping):
            # Support embedded levels (if returned inline) as well as separate /members fetch.
            embedded_levels = sec_scheme.get("levels")
            if isinstance(embedded_levels, list):
                for level in embedded_levels:
                    if not isinstance(level, Mapping) or level.get("id") is None:
                        continue
                    level_id = str(level["id"])
                    members = level.get("members")
                    if isinstance(members, list):
                        security_levels[level_id] = [
                            dict(m) for m in members if isinstance(m, Mapping)
                        ]
            scheme_id = sec_scheme.get("id")
            if scheme_id is not None and not security_levels:
                try:
                    raw_members = await api.list_issue_security_scheme_members(
                        http, cloud_id, str(scheme_id)
                    )
                except ConnectorError:
                    security_scheme_loaded = False
                else:
                    for member in raw_members:
                        level_id_raw = member.get("issueSecurityLevelId")
                        holder_raw = member.get("holder")
                        if level_id_raw is None or not isinstance(holder_raw, Mapping):
                            continue
                        security_levels.setdefault(str(level_id_raw), []).append(dict(holder_raw))

        frozen_grants = tuple(browse_grants)
        frozen_levels = MappingProxyType(
            {level_id: tuple(items) for level_id, items in security_levels.items()}
        )
        return _ProjectAclBundle(
            project_key=project_key,
            project_id=project_id,
            lead_email=lead_email,
            lead_active=lead_active,
            browse_grants=frozen_grants,
            security_levels=frozen_levels,
            security_scheme_loaded=security_scheme_loaded,
            fingerprint=_acl_fingerprint(frozen_grants, frozen_levels),
        )

    @classmethod
    async def _resolve_issue_security(
        cls,
        http: httpx.AsyncClient,
        cloud_id: str,
        issue_fields: Mapping[str, Any],
        acl_bundle: _ProjectAclBundle,
        cache: _RunCache,
    ) -> dict[str, object] | None:
        """Resolve an issue's security level into ``map_acl``'s ``issue_security`` dict."""
        security = issue_fields.get("security")
        if security is None:
            return None
        if not isinstance(security, Mapping) or security.get("id") is None:
            # Security field is set to an unparseable value ⇒ fail closed.
            return {"level_id": "unknown", "members": []}

        level_id = str(security["id"])
        if not acl_bundle.security_scheme_loaded:
            # The issue carries a security level but the scheme failed to load ⇒ fail closed.
            raise _AclUnavailable(level_id)

        holders = acl_bundle.security_levels.get(level_id)
        if holders is None:
            # Unknown security level id ⇒ fail closed (empty members admits nobody).
            return {"level_id": level_id, "members": []}

        resolved_members: list[dict[str, object]] = []
        for holder in holders:
            # Support both Jira's {"type": ...} holder dict and pre-normalized entries.
            holder_type = holder.get("type")
            if holder_type == "anyone":
                resolved_members.append({"type": "anyone"})
            elif holder_type == "user":
                user_obj = holder.get("user")
                param = holder.get("parameter") or holder.get("value")
                account_id = (
                    user_obj.get("accountId")
                    if isinstance(user_obj, Mapping) and user_obj.get("accountId")
                    else param
                )
                email, active = await cls._resolve_user_entry(
                    http,
                    cloud_id,
                    user_obj if isinstance(user_obj, Mapping) else holder,
                    account_id,
                    cache,
                )
                if email is not None:
                    resolved_members.append(
                        {"type": "user", "emailAddress": email, "active": active}
                    )
            elif holder_type == "reporter":
                reporter = issue_fields.get("reporter")
                account_id = reporter.get("accountId") if isinstance(reporter, Mapping) else None
                email, active = await cls._resolve_user_entry(
                    http, cloud_id, reporter, account_id, cache
                )
                if email is not None:
                    resolved_members.append(
                        {"type": "user", "emailAddress": email, "active": active}
                    )
            elif holder_type == "assignee":
                assignee = issue_fields.get("assignee")
                account_id = assignee.get("accountId") if isinstance(assignee, Mapping) else None
                email, active = await cls._resolve_user_entry(
                    http, cloud_id, assignee, account_id, cache
                )
                if email is not None:
                    resolved_members.append(
                        {"type": "user", "emailAddress": email, "active": active}
                    )
            elif holder_type == "projectLead":
                if acl_bundle.lead_email is not None:
                    resolved_members.append(
                        {
                            "type": "user",
                            "emailAddress": acl_bundle.lead_email,
                            "active": acl_bundle.lead_active,
                        }
                    )
            elif holder_type == "projectRole":
                role_obj = holder.get("projectRole")
                role_id = (
                    str(role_obj["id"])
                    if isinstance(role_obj, Mapping) and role_obj.get("id") is not None
                    else str(holder.get("parameter") or holder.get("value") or "")
                )
                if role_id:
                    expanded = await cls._expand_project_role(
                        http,
                        cloud_id,
                        acl_bundle.project_key,
                        role_id,
                        cache,
                        permission=None,
                    )
                    resolved_members.extend(expanded)
                else:
                    resolved_members.append({"type": "projectRole"})
            elif isinstance(holder_type, str) and holder_type:
                resolved_members.append({"type": holder_type})

        return {
            "level_id": level_id,
            "name": str(security.get("name") or ""),
            "members": resolved_members,
        }

    @classmethod
    async def _build_doc(
        cls,
        http: httpx.AsyncClient,
        cfg: _JiraConfig,
        issue: Mapping[str, Any],
        *,
        acl_bundle: _ProjectAclBundle,
        ctx: AclMappingContext | None,
        cache: _RunCache,
    ) -> FetchedDoc | None:
        issue_id = issue.get("id")
        issue_key = issue.get("key")
        fields = issue.get("fields")
        if (
            not isinstance(issue_id, str)
            or not issue_id
            or not isinstance(issue_key, str)
            or not issue_key
            or not isinstance(fields, Mapping)
        ):
            return None

        # Resolve ACL (project browse ∩ optional issue security scheme).
        issue_security = await cls._resolve_issue_security(
            http, cfg.cloud_id, fields, acl_bundle, cache
        )
        raw_acl: dict[str, object] = {
            "grants": list(acl_bundle.browse_grants),
            "issue_security": issue_security,
        }
        effective_ctx = (
            ctx
            if ctx is not None
            else AclMappingContext(
                email_to_user_id=MappingProxyType({}),
                evaluated_at=datetime.fromtimestamp(0, tz=UTC),
            )
        )
        principals = cls.map_acl(raw_acl, effective_ctx)

        scope_ids: set[str] = {f"project:{acl_bundle.project_key}"}
        if acl_bundle.project_id is not None:
            scope_ids.add(f"project_id:{acl_bundle.project_id}")
        if issue_security is not None and isinstance(issue_security.get("level_id"), str):
            scope_ids.add(f"security:{acl_bundle.project_key}:{issue_security['level_id']}")

        # Extract comments (fetch remaining pages if truncated in search response).
        comments_list: list[Mapping[str, Any]] = []
        comment_block = fields.get("comment")
        if isinstance(comment_block, Mapping):
            inline_comments = comment_block.get("comments")
            inline_list = (
                [c for c in inline_comments if isinstance(c, Mapping)]
                if isinstance(inline_comments, list)
                else []
            )
            total_comments = comment_block.get("total")
            if isinstance(total_comments, int) and total_comments > len(inline_list):
                comments_list = list(await api.list_issue_comments(http, cfg.cloud_id, issue_key))
            else:
                comments_list = inline_list

        summary = str(fields.get("summary") or issue_key)
        text = _render_issue_text(
            issue_key=issue_key,
            project_key=acl_bundle.project_key,
            fields=fields,
            comments=comments_list,
        )
        return FetchedDoc(
            title=f"[{issue_key}] {summary}",
            text=text,
            url=_issue_deep_link(cfg, issue_key),
            external_id=issue_id,
            modified_at=_parse_timestamp(fields.get("updated")),
            acl=SourceAcl(principals=principals, scope_ids=frozenset(scope_ids)),
        )

    @classmethod
    async def _refetch_project_cascade(
        cls,
        http: httpx.AsyncClient,
        cfg: _JiraConfig,
        *,
        project_key: str,
        acl_bundle: _ProjectAclBundle,
        ctx: AclMappingContext | None,
        cache: _RunCache,
        budget: int,
    ) -> tuple[list[FetchedDoc], int, set[str], str | None, bool]:
        """Re-examine all issues in a project after a permission/security change."""
        try:
            issues, truncated = await api.search_issues(
                http,
                cfg.cloud_id,
                jql=f'project = "{project_key}" ORDER BY updated ASC',
                fields=_ISSUE_FIELDS,
                max_items=budget,
            )
        except ConnectorError:
            return [], 0, set(), None, False

        if truncated:
            return [], len(issues), set(), None, False

        docs: list[FetchedDoc] = []
        current_ids: set[str] = set()
        max_updated: datetime | None = None
        used = 0
        for issue in issues:
            if used >= budget:
                return docs, used, current_ids, None, False
            used += 1
            issue_id = issue.get("id")
            if not isinstance(issue_id, str) or not issue_id:
                return docs, used, current_ids, None, False
            current_ids.add(issue_id)
            try:
                doc = await cls._build_doc(
                    http, cfg, issue, acl_bundle=acl_bundle, ctx=ctx, cache=cache
                )
            except _AclUnavailable:
                return docs, used, current_ids, None, False
            if doc is None:
                return docs, used, current_ids, None, False
            if doc.modified_at is not None and (
                max_updated is None or doc.modified_at > max_updated
            ):
                max_updated = doc.modified_at
            docs.append(doc)

        return (
            docs,
            used,
            current_ids,
            _format_iso_utc(max_updated) if max_updated is not None else None,
            True,
        )


def _render_issue_text(
    *,
    issue_key: str,
    project_key: str,
    fields: Mapping[str, Any],
    comments: list[Mapping[str, Any]],
) -> str:
    """Format a Jira issue's structured metadata, description, custom fields & comments."""
    summary = str(fields.get("summary") or "")
    lines: list[str] = [f"Issue: {issue_key} — {summary}" if summary else f"Issue: {issue_key}"]
    lines.append(f"Project: {project_key}")

    def _named(obj: object, *keys: str) -> str | None:
        if not isinstance(obj, Mapping):
            return None
        for k in keys:
            val = obj.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None

    issue_type = _named(fields.get("issuetype"), "name")
    if issue_type:
        lines.append(f"Type: {issue_type}")
    status = _named(fields.get("status"), "name")
    if status:
        lines.append(f"Status: {status}")
    priority = _named(fields.get("priority"), "name")
    if priority:
        lines.append(f"Priority: {priority}")
    assignee = _named(fields.get("assignee"), "displayName", "emailAddress")
    if assignee:
        lines.append(f"Assignee: {assignee}")
    reporter = _named(fields.get("reporter"), "displayName", "emailAddress")
    if reporter:
        lines.append(f"Reporter: {reporter}")

    parent = fields.get("parent")
    if isinstance(parent, Mapping):
        parent_key = parent.get("key")
        parent_fields = parent.get("fields")
        parent_summary = (
            parent_fields.get("summary") if isinstance(parent_fields, Mapping) else None
        )
        if isinstance(parent_key, str) and parent_key:
            label = f"{parent_key} ({parent_summary})" if parent_summary else parent_key
            lines.append(f"Epic/Parent: {label}")

    labels = fields.get("labels")
    if isinstance(labels, list):
        clean_labels = [str(lbl) for lbl in labels if isinstance(lbl, str) and lbl]
        if clean_labels:
            lines.append(f"Labels: {', '.join(clean_labels)}")

    security = fields.get("security")
    sec_name = _named(security, "name")
    if sec_name:
        lines.append(f"Security Level: {sec_name}")

    # Render non-empty custom fields deterministically.
    custom_lines: list[str] = []
    for key in sorted(fields):
        if key in _STANDARD_FIELD_KEYS or not key.startswith("customfield_"):
            continue
        rendered = _format_custom_value(fields[key])
        if rendered is not None:
            custom_lines.append(f"{key}: {rendered}")
    if custom_lines:
        lines.append("")
        lines.append("Custom Fields:")
        lines.extend(custom_lines)

    description = _extract_adf_text(fields.get("description")).strip()
    if description:
        lines.append("")
        lines.append("Description:")
        lines.append(description)

    if comments:
        rendered_comments: list[str] = []
        for comment in comments:
            author = _named(comment.get("author"), "displayName", "emailAddress") or "Unknown"
            created = str(comment.get("created") or "")
            body = _extract_adf_text(comment.get("body")).strip()
            if not body:
                continue
            header = f"{author} ({created}):" if created else f"{author}:"
            rendered_comments.append(f"{header}\n{body}")
        if rendered_comments:
            lines.append("")
            lines.append("Comments:")
            lines.append("\n\n".join(rendered_comments))

    return "\n".join(lines)


__all__ = ("JiraConnector",)
