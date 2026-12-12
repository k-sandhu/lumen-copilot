"""The Linear connector — read-only sync + team ACL mirror + incremental cursor.

Issue #1150, ADR-0019 §2/§3/§4. The single module boundary that talks to Linear
(ADR-0004): plain httpx GraphQL POST against ``https://api.linear.app/graphql``
over the framework's guarded, authenticated ``run.http`` — no vendor SDK, no
vault/DB/config-secret access from connector code.

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Linear OAuth 2.0 endpoints + pinned hosts
  (``linear.app``, ``api.linear.app``);
* ``fetch_account_email(http)`` — post-exchange identity probe (``viewer``);
* ``sync(source, run)`` — full enumeration of teams, projects, cycles, issues,
  and comments with Linear deep links; baseline ``updatedAt`` cursor captured
  **before** enumeration begins;
* ``fetch_changes(source, cursor, run)`` — ``updatedAt`` cursor-based
  incremental replay yielding :class:`SyncPage`\\ s with trashed/archived
  deletion reconciliation and team-level container cascade invalidation
  (``stale_scope_ids`` + budget-bounded descendant re-examination; unprovable
  states emit ``PageIntegrity.INCOMPLETE``);
* ``map_acl(raw, ctx)`` — pure, fail-closed public-vs-private team ACL mapper
  (:mod:`app.connectors.linear.acl`).
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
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
from app.connectors.linear import api
from app.connectors.linear.acl import (
    build_team_acl_payload,
    intersect_team_acls,
)
from app.connectors.linear.acl import (
    map_acl as _map_acl_impl,
)
from app.connectors.oauth import OAuthSpec
from app.core.logging import get_logger
from app.domain.entities import Source

_CURSOR_PREFIX = "linear-v1:"

# Allowed top-level keys in the user-supplied source config (closed set, INV-8).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "team_keys",
        "workspace_slug",
        "include_projects",
        "include_cycles",
        "include_comments",
    }
)

_TEAM_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

# Per-run descendant re-examination cap on a team ACL cascade (ADR-0019 §3).
# More descendants than this ⇒ PageIntegrity.INCOMPLETE (fail closed).
_CASCADE_REFETCH_BUDGET = 200


@dataclass(frozen=True, slots=True)
class _LinearConfig:
    """Parsed, validated Linear source configuration."""

    team_keys: tuple[str, ...]
    workspace_slug: str | None
    include_projects: bool
    include_cycles: bool
    include_comments: bool

    def allows_team_key(self, key: str | None) -> bool:
        if not self.team_keys:
            return True
        if not isinstance(key, str) or not key:
            return False
        return key.upper() in self.team_keys


@dataclass(frozen=True, slots=True)
class _TeamSnapshot:
    """Resolved per-run team metadata + mirrored principals."""

    team_id: str
    key: str
    name: str
    private: bool | None
    archived: bool
    updated_at: datetime | None
    principals: frozenset[str]
    raw: Mapping[str, Any]


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _format_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _format_cursor(dt: datetime) -> str:
    return f"{_CURSOR_PREFIX}{_format_iso(dt)}"


def _parse_cursor(cursor: str) -> tuple[str, datetime]:
    """Validate and decode a Linear incremental cursor (fail closed)."""
    if not isinstance(cursor, str) or not cursor.startswith(_CURSOR_PREFIX):
        raise CursorExpiredError("invalid or unrecognized linear sync cursor")
    raw_ts = cursor[len(_CURSOR_PREFIX) :]
    parsed = _parse_iso(raw_ts)
    if parsed is None:
        raise CursorExpiredError("malformed linear sync cursor timestamp")
    return _format_iso(parsed), parsed


def _parse_config(config: Mapping[str, object]) -> _LinearConfig:
    raw_keys = config.get("team_keys")
    team_keys: tuple[str, ...] = ()
    if isinstance(raw_keys, list):
        cleaned = sorted(
            {str(k).strip().upper() for k in raw_keys if isinstance(k, str) and k.strip()}
        )
        team_keys = tuple(cleaned)
    raw_slug = config.get("workspace_slug")
    slug = raw_slug.strip().lower() if isinstance(raw_slug, str) and raw_slug.strip() else None
    include_projects = config.get("include_projects", True) is not False
    include_cycles = config.get("include_cycles", True) is not False
    include_comments = config.get("include_comments", True) is not False
    return _LinearConfig(
        team_keys=team_keys,
        workspace_slug=slug,
        include_projects=include_projects,
        include_cycles=include_cycles,
        include_comments=include_comments,
    )


def _effective_acl_ctx(ctx: AclMappingContext | None) -> AclMappingContext:
    """Fail closed without an identity snapshot (allocated per call, P3-safe)."""
    if ctx is not None:
        return ctx
    return AclMappingContext(
        email_to_user_id=MappingProxyType({}),
        evaluated_at=datetime.fromtimestamp(0, tz=UTC),
    )


def _scope_id_for_team(team_id: str) -> str:
    return f"team:{team_id}"


def _base_app_url(slug: str | None) -> str:
    if slug:
        return f"https://linear.app/{slug}"
    return "https://linear.app"


def _deep_link(explicit: object, fallback: str) -> str:
    if isinstance(explicit, str) and explicit.startswith("https://"):
        return explicit
    return fallback


def _build_team_doc(snapshot: _TeamSnapshot, *, slug: str | None) -> FetchedDoc:
    description = snapshot.raw.get("description")
    desc_text = description.strip() if isinstance(description, str) and description.strip() else ""
    visibility = "Private" if snapshot.private is True else "Public"
    lines = [
        f"Linear Team: {snapshot.name} ({snapshot.key})",
        f"Visibility: {visibility}",
    ]
    if desc_text:
        lines.append("")
        lines.append(desc_text)
    fallback_url = f"{_base_app_url(slug)}/team/{snapshot.key}"
    return FetchedDoc(
        title=f"Team: {snapshot.name} ({snapshot.key})",
        text="\n".join(lines),
        url=_deep_link(snapshot.raw.get("url"), fallback_url),
        external_id=f"team:{snapshot.team_id}",
        modified_at=snapshot.updated_at,
        acl=SourceAcl(
            principals=snapshot.principals,
            scope_ids=frozenset({_scope_id_for_team(snapshot.team_id)}),
        ),
    )


def _project_teams(project: Mapping[str, Any]) -> list[dict[str, Any]]:
    teams_conn = project.get("teams")
    if isinstance(teams_conn, Mapping):
        nodes = teams_conn.get("nodes")
        if isinstance(nodes, list):
            return [dict(n) for n in nodes if isinstance(n, Mapping)]
    return []


def _build_project_doc(
    project: Mapping[str, Any],
    *,
    team_snapshots: Mapping[str, _TeamSnapshot],
    tenant_principal: str,
    slug: str | None,
) -> FetchedDoc | None:
    project_id = project.get("id")
    if not isinstance(project_id, str) or not project_id:
        return None
    name = project.get("name")
    title = name.strip() if isinstance(name, str) and name.strip() else project_id
    teams = _project_teams(project)
    team_ids: list[str] = []
    team_acls: list[frozenset[str]] = []
    team_names: list[str] = []
    for team in teams:
        tid = team.get("id")
        if not isinstance(tid, str) or not tid:
            # Unknown team ⇒ fail closed.
            return None
        snap = team_snapshots.get(tid)
        if snap is None:
            # Team not in fetched snapshot ⇒ fail closed (cannot prove ACL).
            team_acls.append(frozenset())
            team_ids.append(tid)
            continue
        team_ids.append(tid)
        team_acls.append(snap.principals)
        team_names.append(f"{snap.name} ({snap.key})")

    principals = intersect_team_acls(team_acls, tenant_principal=tenant_principal)
    scope_ids = frozenset(_scope_id_for_team(tid) for tid in team_ids)

    lines = [f"Linear Project: {title}"]
    state = project.get("state")
    if isinstance(state, str) and state:
        lines.append(f"State: {state}")
    if team_names:
        lines.append(f"Teams: {', '.join(team_names)}")
    start_date = project.get("startDate")
    target_date = project.get("targetDate")
    if isinstance(start_date, str) and start_date:
        lines.append(f"Start Date: {start_date}")
    if isinstance(target_date, str) and target_date:
        lines.append(f"Target Date: {target_date}")
    description = project.get("description")
    if isinstance(description, str) and description.strip():
        lines.append("")
        lines.append(description.strip())

    slug_id = project.get("slugId")
    proj_slug = slug_id if isinstance(slug_id, str) and slug_id else project_id
    fallback_url = f"{_base_app_url(slug)}/project/{proj_slug}"
    return FetchedDoc(
        title=f"Project: {title}",
        text="\n".join(lines),
        url=_deep_link(project.get("url"), fallback_url),
        external_id=f"project:{project_id}",
        modified_at=_parse_iso(project.get("updatedAt")),
        acl=SourceAcl(principals=principals, scope_ids=scope_ids),
    )


def _build_cycle_doc(
    cycle: Mapping[str, Any],
    *,
    team_snap: _TeamSnapshot,
    slug: str | None,
) -> FetchedDoc | None:
    cycle_id = cycle.get("id")
    if not isinstance(cycle_id, str) or not cycle_id:
        return None
    number = cycle.get("number")
    raw_name = cycle.get("name")
    label = f"Cycle {number}" if isinstance(number, int) else f"Cycle {cycle_id}"
    title = (
        f"[{team_snap.key}] {label}: {raw_name.strip()}"
        if isinstance(raw_name, str) and raw_name.strip()
        else f"[{team_snap.key}] {label}"
    )
    lines = [
        f"Linear Cycle: {title}",
        f"Team: {team_snap.name} ({team_snap.key})",
    ]
    for key_name, field_label in (
        ("startsAt", "Starts"),
        ("endsAt", "Ends"),
        ("completedAt", "Completed"),
    ):
        val = cycle.get(key_name)
        if isinstance(val, str) and val:
            lines.append(f"{field_label}: {val}")
    description = cycle.get("description")
    if isinstance(description, str) and description.strip():
        lines.append("")
        lines.append(description.strip())

    cycle_segment = str(number) if isinstance(number, int) else cycle_id
    fallback_url = f"{_base_app_url(slug)}/team/{team_snap.key}/cycle/{cycle_segment}"
    return FetchedDoc(
        title=title,
        text="\n".join(lines),
        url=_deep_link(cycle.get("url"), fallback_url),
        external_id=f"cycle:{cycle_id}",
        modified_at=_parse_iso(cycle.get("updatedAt")),
        acl=SourceAcl(
            principals=team_snap.principals,
            scope_ids=frozenset({_scope_id_for_team(team_snap.team_id)}),
        ),
    )


def _person_label(person: object) -> str | None:
    if not isinstance(person, Mapping):
        return None
    name = person.get("name")
    email = person.get("email")
    if isinstance(name, str) and name.strip():
        if isinstance(email, str) and email.strip():
            return f"{name.strip()} <{email.strip()}>"
        return name.strip()
    if isinstance(email, str) and email.strip():
        return email.strip()
    return None


def _issue_deep_link(issue: Mapping[str, Any], *, slug: str | None) -> str:
    identifier = issue.get("identifier")
    issue_id = issue.get("id")
    ident = (
        identifier
        if isinstance(identifier, str) and identifier
        else (issue_id if isinstance(issue_id, str) and issue_id else "unknown")
    )
    fallback = f"{_base_app_url(slug)}/issue/{ident}"
    return _deep_link(issue.get("url"), fallback)


def _build_issue_doc(
    issue: Mapping[str, Any],
    *,
    team_snap: _TeamSnapshot,
    active_comments: Sequence[Mapping[str, Any]],
    slug: str | None,
) -> FetchedDoc | None:
    issue_id = issue.get("id")
    if not isinstance(issue_id, str) or not issue_id:
        return None
    identifier = issue.get("identifier")
    ident = identifier if isinstance(identifier, str) and identifier else issue_id
    raw_title = issue.get("title")
    issue_title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else ident
    title = f"[{ident}] {issue_title}"

    lines = [
        f"Linear Issue: {title}",
        f"Team: {team_snap.name} ({team_snap.key})",
    ]
    state = issue.get("state")
    if isinstance(state, Mapping) and isinstance(state.get("name"), str) and state["name"]:
        lines.append(f"State: {state['name']}")
    priority_label = issue.get("priorityLabel")
    if isinstance(priority_label, str) and priority_label:
        lines.append(f"Priority: {priority_label}")
    assignee = _person_label(issue.get("assignee"))
    if assignee:
        lines.append(f"Assignee: {assignee}")
    creator = _person_label(issue.get("creator"))
    if creator:
        lines.append(f"Creator: {creator}")
    project = issue.get("project")
    if isinstance(project, Mapping) and isinstance(project.get("name"), str) and project["name"]:
        lines.append(f"Project: {project['name']}")
    cycle = issue.get("cycle")
    if isinstance(cycle, Mapping):
        c_num = cycle.get("number")
        c_name = cycle.get("name")
        if isinstance(c_name, str) and c_name.strip():
            lines.append(f"Cycle: {c_name.strip()}")
        elif isinstance(c_num, int):
            lines.append(f"Cycle: {c_num}")
    labels_conn = issue.get("labels")
    if isinstance(labels_conn, Mapping) and isinstance(labels_conn.get("nodes"), list):
        label_names = [
            str(lb["name"])
            for lb in labels_conn["nodes"]
            if isinstance(lb, Mapping) and isinstance(lb.get("name"), str) and lb["name"]
        ]
        if label_names:
            lines.append(f"Labels: {', '.join(label_names)}")

    description = issue.get("description")
    if isinstance(description, str) and description.strip():
        lines.append("")
        lines.append(description.strip())

    if active_comments:
        lines.append("")
        lines.append("Comments:")
        for comment in active_comments:
            body = comment.get("body")
            if not isinstance(body, str) or not body.strip():
                continue
            author = _person_label(comment.get("user")) or "Unknown"
            created = comment.get("createdAt")
            stamp = f" ({created})" if isinstance(created, str) and created else ""
            lines.append(f"- {author}{stamp}: {body.strip()}")

    return FetchedDoc(
        title=title,
        text="\n".join(lines),
        url=_issue_deep_link(issue, slug=slug),
        external_id=f"issue:{issue_id}",
        modified_at=_parse_iso(issue.get("updatedAt")),
        acl=SourceAcl(
            principals=team_snap.principals,
            scope_ids=frozenset({_scope_id_for_team(team_snap.team_id)}),
        ),
    )


def _build_comment_doc(
    comment: Mapping[str, Any],
    *,
    issue: Mapping[str, Any],
    team_snap: _TeamSnapshot,
    slug: str | None,
) -> FetchedDoc | None:
    comment_id = comment.get("id")
    body = comment.get("body")
    if not isinstance(comment_id, str) or not comment_id:
        return None
    if not isinstance(body, str) or not body.strip():
        return None
    identifier = issue.get("identifier")
    issue_id = issue.get("id")
    ident = (
        identifier
        if isinstance(identifier, str) and identifier
        else (issue_id if isinstance(issue_id, str) and issue_id else "issue")
    )
    raw_issue_title = issue.get("title")
    issue_title = (
        raw_issue_title.strip()
        if isinstance(raw_issue_title, str) and raw_issue_title.strip()
        else ident
    )
    author = _person_label(comment.get("user")) or "Unknown"
    issue_url = _issue_deep_link(issue, slug=slug)
    fallback_url = f"{issue_url}#comment-{comment_id}"
    lines = [
        f"Comment on [{ident}] {issue_title}",
        f"Team: {team_snap.name} ({team_snap.key})",
        f"Author: {author}",
        "",
        body.strip(),
    ]
    return FetchedDoc(
        title=f"Comment on [{ident}] {issue_title}",
        text="\n".join(lines),
        url=_deep_link(comment.get("url"), fallback_url),
        external_id=f"comment:{comment_id}",
        modified_at=_parse_iso(comment.get("updatedAt")) or _parse_iso(comment.get("createdAt")),
        acl=SourceAcl(
            principals=team_snap.principals,
            scope_ids=frozenset({_scope_id_for_team(team_snap.team_id)}),
        ),
    )


def _resolved_comments_of(issue: Mapping[str, Any]) -> list[dict[str, Any]]:
    resolved = issue.get("_resolved_comments")
    if isinstance(resolved, list):
        return [dict(c) for c in resolved if isinstance(c, Mapping)]
    comments_conn = issue.get("comments")
    if isinstance(comments_conn, Mapping) and isinstance(comments_conn.get("nodes"), list):
        return [dict(c) for c in comments_conn["nodes"] if isinstance(c, Mapping)]
    return []


def _resolved_members_of(team: Mapping[str, Any]) -> list[dict[str, Any]]:
    resolved = team.get("_resolved_members")
    if isinstance(resolved, list):
        return [dict(m) for m in resolved if isinstance(m, Mapping)]
    members_conn = team.get("members")
    if isinstance(members_conn, Mapping) and isinstance(members_conn.get("nodes"), list):
        return [dict(m) for m in members_conn["nodes"] if isinstance(m, Mapping)]
    return []


def _is_deleted_item(item: Mapping[str, Any]) -> bool:
    return item.get("trashed") is True or bool(item.get("archivedAt"))


def _max_dt(current: datetime, candidate: datetime | None) -> datetime:
    if candidate is not None and candidate > current:
        return candidate
    return current


@dataclass(frozen=True, eq=False, repr=False)
class LinearConnector:
    """The managed Linear connector (issue #1150, ADR-0019)."""

    name = "linear"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalize Linear source config (closed set, INV-8).

        All fields are optional (``{}`` syncs all accessible teams in the
        connected Linear workspace):

        * ``team_keys`` — non-empty list of Linear team keys (e.g. ``["ENG"]``);
        * ``workspace_slug`` — optional workspace URL slug for fallback links;
        * ``include_projects`` / ``include_cycles`` / ``include_comments`` —
          booleans (default ``True``).

        Unknown keys or invalid value types raise :class:`ConnectorConfigError`
        with ``code="invalid_config"`` (→ 422).
        """
        if not isinstance(config, dict):
            raise ConnectorConfigError("linear config must be a JSON object")
        unknown = sorted(set(config) - _ALLOWED_CONFIG_KEYS)
        if unknown:
            raise ConnectorConfigError(f"unknown linear config key(s): {', '.join(unknown)}")

        validated: dict[str, object] = {}

        if "team_keys" in config and config["team_keys"] is not None:
            raw_keys = config["team_keys"]
            if not isinstance(raw_keys, list) or not raw_keys:
                raise ConnectorConfigError("team_keys must be a non-empty list of team key strings")
            normalized_keys: list[str] = []
            seen: set[str] = set()
            for entry in raw_keys:
                if not isinstance(entry, str) or not entry.strip():
                    raise ConnectorConfigError(
                        "every entry in team_keys must be a non-empty string"
                    )
                key = entry.strip().upper()
                if not _TEAM_KEY_RE.match(key):
                    raise ConnectorConfigError(f"invalid Linear team key {entry!r}")
                if key not in seen:
                    seen.add(key)
                    normalized_keys.append(key)
            validated["team_keys"] = sorted(normalized_keys)

        if "workspace_slug" in config and config["workspace_slug"] is not None:
            raw_slug = config["workspace_slug"]
            if not isinstance(raw_slug, str) or not raw_slug.strip():
                raise ConnectorConfigError("workspace_slug must be a non-empty string")
            slug = raw_slug.strip().lower()
            if not _SLUG_RE.match(slug):
                raise ConnectorConfigError(f"invalid Linear workspace_slug {raw_slug!r}")
            validated["workspace_slug"] = slug

        for flag in ("include_projects", "include_cycles", "include_comments"):
            if flag in config:
                val = config[flag]
                if not isinstance(val, bool):
                    raise ConnectorConfigError(f"{flag} must be a boolean")
                validated[flag] = val
            else:
                validated[flag] = True

        return validated

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Linear OAuth 2.0 endpoints + pinned host set (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://linear.app/oauth/authorize",
            token_url="https://api.linear.app/oauth/token",
            scopes=("read",),
            client_id=get_settings().linear_oauth_client_id,
            client_secret=get_settings().linear_oauth_client_secret,
            allowed_hosts=("linear.app", "api.linear.app"),
            extra_authorize_params={"prompt": "consent"},
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """The provider-verified Linear account identity (``viewer`` query)."""
        return await api.fetch_viewer_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed Linear team ACL mapper (see ``acl.py``)."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe via Linear's ``viewer`` GraphQL query."""
        try:
            email = await api.fetch_viewer_email(run.http)
        except Exception as exc:  # noqa: BLE001 — a probe fault is a health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- internal team snapshot helper ---------------------------------------

    @classmethod
    def _build_team_snapshots(
        cls,
        teams: Sequence[Mapping[str, Any]],
        *,
        ctx: AclMappingContext,
    ) -> dict[str, _TeamSnapshot]:
        snapshots: dict[str, _TeamSnapshot] = {}
        for team in teams:
            team_id = team.get("id")
            if not isinstance(team_id, str) or not team_id:
                continue
            key_raw = team.get("key")
            key = (
                key_raw.strip().upper() if isinstance(key_raw, str) and key_raw.strip() else team_id
            )
            name_raw = team.get("name")
            name = name_raw.strip() if isinstance(name_raw, str) and name_raw.strip() else key
            private = team.get("private") if isinstance(team.get("private"), bool) else None
            archived = bool(team.get("archivedAt"))
            members = _resolved_members_of(team)
            raw_acl = build_team_acl_payload(team, members)
            principals = cls.map_acl(raw_acl, ctx)
            snapshots[team_id] = _TeamSnapshot(
                team_id=team_id,
                key=key,
                name=name,
                private=private,
                archived=archived,
                updated_at=_parse_iso(team.get("updatedAt")),
                principals=principals,
                raw=team,
            )
        return snapshots

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full enumeration of Linear teams, projects, cycles, issues, comments.

        Captures the baseline ``updatedAt`` cursor **before** enumeration so
        any item modified while enumeration is in flight is picked up by the
        first incremental replay (ADR-0019 §3).
        """
        cfg = _parse_config(source.config)
        ctx = _effective_acl_ctx(run.acl_context)

        # 1. Capture baseline timestamp BEFORE enumeration starts.
        baseline_cursor = _format_cursor(datetime.now(UTC))

        # 2. Fetch teams + memberships to build the complete team ACL map.
        raw_teams = await api.list_teams(run.http)
        all_snapshots = cls._build_team_snapshots(raw_teams, ctx=ctx)

        docs: list[FetchedDoc] = []
        skipped = 0

        in_scope_team_ids: set[str] = set()
        for snap in all_snapshots.values():
            if not cfg.allows_team_key(snap.key):
                continue
            if snap.archived:
                skipped += 1
                continue
            in_scope_team_ids.add(snap.team_id)
            docs.append(_build_team_doc(snap, slug=cfg.workspace_slug))

        # 3. Projects (ACL = intersection across all teams on the project).
        if cfg.include_projects:
            projects = await api.list_projects(run.http)
            for project in projects:
                if _is_deleted_item(project):
                    skipped += 1
                    continue
                proj_teams = _project_teams(project)
                proj_team_ids = {
                    str(t["id"]) for t in proj_teams if isinstance(t.get("id"), str) and t["id"]
                }
                if cfg.team_keys and not (proj_team_ids & in_scope_team_ids):
                    continue
                doc = _build_project_doc(
                    project,
                    team_snapshots=all_snapshots,
                    tenant_principal=ctx.tenant_principal,
                    slug=cfg.workspace_slug,
                )
                if doc is None:
                    skipped += 1
                    continue
                docs.append(doc)

        # 4. Cycles.
        if cfg.include_cycles:
            cycles = await api.list_cycles(run.http)
            for cycle in cycles:
                if _is_deleted_item(cycle):
                    skipped += 1
                    continue
                team_ref = cycle.get("team")
                team_id = team_ref.get("id") if isinstance(team_ref, Mapping) else None
                if not isinstance(team_id, str) or team_id not in in_scope_team_ids:
                    continue
                doc = _build_cycle_doc(
                    cycle, team_snap=all_snapshots[team_id], slug=cfg.workspace_slug
                )
                if doc is None:
                    skipped += 1
                    continue
                docs.append(doc)

        # 5. Issues + comments.
        issues = await api.list_issues(run.http)
        for issue in issues:
            if _is_deleted_item(issue):
                skipped += 1
                continue
            team_ref = issue.get("team")
            team_id = team_ref.get("id") if isinstance(team_ref, Mapping) else None
            if not isinstance(team_id, str) or team_id not in in_scope_team_ids:
                continue
            team_snap = all_snapshots[team_id]
            raw_comments = _resolved_comments_of(issue)
            active_comments = [c for c in raw_comments if not _is_deleted_item(c)]
            issue_doc = _build_issue_doc(
                issue,
                team_snap=team_snap,
                active_comments=active_comments if cfg.include_comments else (),
                slug=cfg.workspace_slug,
            )
            if issue_doc is None:
                skipped += 1
                continue
            docs.append(issue_doc)
            if cfg.include_comments:
                for comment in active_comments:
                    comment_doc = _build_comment_doc(
                        comment,
                        issue=issue,
                        team_snap=team_snap,
                        slug=cfg.workspace_slug,
                    )
                    if comment_doc is not None:
                        docs.append(comment_doc)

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
        """Incremental ``updatedAt`` replay yielding atomic :class:`SyncPage`\\ s.

        * Invalid/malformed cursor raises :class:`CursorExpiredError` **before**
          any page is yielded.
        * Trashed or archived items (and items moved outside ``team_keys``) are
          reconciled via ``deleted_external_ids``.
        * A team updated since ``cursor`` emits ``team:<id>`` in
          ``stale_scope_ids`` and triggers budget-bounded descendant
          re-examination (ADR-0019 §3). Enumeration failure or budget
          exhaustion sets ``integrity=PageIntegrity.INCOMPLETE``.
        """
        since_iso, since_dt = _parse_cursor(cursor)
        cfg = _parse_config(source.config)
        ctx = _effective_acl_ctx(run.acl_context)

        # Fetch complete team directory so every team ACL is current and team
        # permission changes since `since_dt` are detected.
        raw_teams = await api.list_teams(run.http)
        all_snapshots = cls._build_team_snapshots(raw_teams, ctx=ctx)

        in_scope_team_ids: set[str] = set()
        team_upserts: dict[str, FetchedDoc] = {}
        team_deleted: set[str] = set()
        stale_scopes: set[str] = set()
        refetch_team_ids: set[str] = set()
        high_water = since_dt

        for snap in all_snapshots.values():
            if not cfg.allows_team_key(snap.key):
                continue
            if snap.updated_at is not None:
                high_water = _max_dt(high_water, snap.updated_at)
            team_changed = snap.updated_at is not None and snap.updated_at >= since_dt
            if snap.archived:
                if team_changed:
                    team_deleted.add(f"team:{snap.team_id}")
                    stale_scopes.add(_scope_id_for_team(snap.team_id))
                continue
            in_scope_team_ids.add(snap.team_id)
            if team_changed:
                doc = _build_team_doc(snap, slug=cfg.workspace_slug)
                if doc.external_id is not None:
                    team_upserts[doc.external_id] = doc
                stale_scopes.add(_scope_id_for_team(snap.team_id))
                refetch_team_ids.add(snap.team_id)

        # Page through updated issues; intermediate pages commit under the safe
        # resume floor `since_dt`, terminal page commits the new high-water mark
        # along with updated projects/cycles/comments and cascade re-examinations.
        page_after: str | None = None
        seen_comment_ids: set[str] = set()
        first_page = True
        while True:
            batch, next_after = await api.list_issues_page(
                run.http, updated_after=since_iso, after=page_after
            )
            page_upserts: dict[str, FetchedDoc] = {}
            page_deleted: set[str] = set()
            page_stale: set[str] = set()
            incomplete = False

            if first_page:
                page_upserts.update(team_upserts)
                page_deleted.update(team_deleted)
                page_stale.update(stale_scopes)
                first_page = False

            for issue in batch:
                issue_id = issue.get("id")
                if not isinstance(issue_id, str) or not issue_id:
                    incomplete = True
                    continue
                high_water = _max_dt(high_water, _parse_iso(issue.get("updatedAt")))
                raw_comments = _resolved_comments_of(issue)

                if _is_deleted_item(issue):
                    page_deleted.add(f"issue:{issue_id}")
                    for comment in raw_comments:
                        cid = comment.get("id")
                        if isinstance(cid, str) and cid:
                            page_deleted.add(f"comment:{cid}")
                            seen_comment_ids.add(cid)
                    continue

                team_ref = issue.get("team")
                team_id = team_ref.get("id") if isinstance(team_ref, Mapping) else None
                team_key = team_ref.get("key") if isinstance(team_ref, Mapping) else None
                if not isinstance(team_id, str) or not team_id:
                    # Live issue with missing team metadata ⇒ rights unprovable.
                    get_logger(__name__).warning("linear.issue_team_missing", issue_id=issue_id)
                    incomplete = True
                    continue

                if cfg.team_keys and not cfg.allows_team_key(
                    str(team_key) if isinstance(team_key, str) else None
                ):
                    # Moved out of configured team_keys scope ⇒ reconcile away.
                    page_deleted.add(f"issue:{issue_id}")
                    for comment in raw_comments:
                        cid = comment.get("id")
                        if isinstance(cid, str) and cid:
                            page_deleted.add(f"comment:{cid}")
                            seen_comment_ids.add(cid)
                    continue

                team_snap = all_snapshots.get(team_id)
                if team_snap is None or team_snap.private is None:
                    # Unknown team or unknown visibility ⇒ rights unprovable.
                    get_logger(__name__).warning(
                        "linear.issue_team_unknown", issue_id=issue_id, team_id=team_id
                    )
                    incomplete = True
                    continue
                if team_snap.archived:
                    page_deleted.add(f"issue:{issue_id}")
                    continue

                active_comments: list[dict[str, Any]] = []
                for comment in raw_comments:
                    cid = comment.get("id")
                    if isinstance(cid, str) and cid:
                        seen_comment_ids.add(cid)
                    high_water = _max_dt(high_water, _parse_iso(comment.get("updatedAt")))
                    if _is_deleted_item(comment):
                        if isinstance(cid, str) and cid:
                            page_deleted.add(f"comment:{cid}")
                    else:
                        active_comments.append(comment)

                issue_doc = _build_issue_doc(
                    issue,
                    team_snap=team_snap,
                    active_comments=active_comments if cfg.include_comments else (),
                    slug=cfg.workspace_slug,
                )
                if issue_doc is not None and issue_doc.external_id is not None:
                    page_upserts[issue_doc.external_id] = issue_doc

                if cfg.include_comments:
                    for comment in active_comments:
                        comment_doc = _build_comment_doc(
                            comment,
                            issue=issue,
                            team_snap=team_snap,
                            slug=cfg.workspace_slug,
                        )
                        if comment_doc is not None and comment_doc.external_id is not None:
                            page_upserts[comment_doc.external_id] = comment_doc

            terminal = next_after is None
            if terminal:
                # Updated projects.
                if cfg.include_projects:
                    projects = await api.list_projects(run.http, updated_after=since_iso)
                    for project in projects:
                        pid = project.get("id")
                        if not isinstance(pid, str) or not pid:
                            incomplete = True
                            continue
                        high_water = _max_dt(high_water, _parse_iso(project.get("updatedAt")))
                        if _is_deleted_item(project):
                            page_deleted.add(f"project:{pid}")
                            continue
                        proj_teams = _project_teams(project)
                        proj_team_ids = {
                            str(t["id"])
                            for t in proj_teams
                            if isinstance(t.get("id"), str) and t["id"]
                        }
                        if cfg.team_keys and not (proj_team_ids & in_scope_team_ids):
                            page_deleted.add(f"project:{pid}")
                            continue
                        proj_doc = _build_project_doc(
                            project,
                            team_snapshots=all_snapshots,
                            tenant_principal=ctx.tenant_principal,
                            slug=cfg.workspace_slug,
                        )
                        if proj_doc is not None and proj_doc.external_id is not None:
                            page_upserts[proj_doc.external_id] = proj_doc

                # Updated cycles.
                if cfg.include_cycles:
                    cycles = await api.list_cycles(run.http, updated_after=since_iso)
                    for cycle in cycles:
                        cid = cycle.get("id")
                        if not isinstance(cid, str) or not cid:
                            incomplete = True
                            continue
                        high_water = _max_dt(high_water, _parse_iso(cycle.get("updatedAt")))
                        if _is_deleted_item(cycle):
                            page_deleted.add(f"cycle:{cid}")
                            continue
                        team_ref = cycle.get("team")
                        tid = team_ref.get("id") if isinstance(team_ref, Mapping) else None
                        if not isinstance(tid, str) or tid not in all_snapshots:
                            incomplete = True
                            continue
                        if tid not in in_scope_team_ids:
                            page_deleted.add(f"cycle:{cid}")
                            continue
                        cycle_doc = _build_cycle_doc(
                            cycle, team_snap=all_snapshots[tid], slug=cfg.workspace_slug
                        )
                        if cycle_doc is not None and cycle_doc.external_id is not None:
                            page_upserts[cycle_doc.external_id] = cycle_doc

                # Standalone updated/archived comments (deduplicated against
                # comments already processed via updated issues).
                if cfg.include_comments:
                    extra_comments = await api.list_comments(run.http, updated_after=since_iso)
                    for comment in extra_comments:
                        cid = comment.get("id")
                        if not isinstance(cid, str) or not cid:
                            incomplete = True
                            continue
                        if cid in seen_comment_ids:
                            continue
                        high_water = _max_dt(high_water, _parse_iso(comment.get("updatedAt")))
                        parent_issue = comment.get("issue")
                        if _is_deleted_item(comment) or (
                            isinstance(parent_issue, Mapping) and _is_deleted_item(parent_issue)
                        ):
                            page_deleted.add(f"comment:{cid}")
                            continue
                        if not isinstance(parent_issue, Mapping):
                            incomplete = True
                            continue
                        team_ref = parent_issue.get("team")
                        tid = team_ref.get("id") if isinstance(team_ref, Mapping) else None
                        if not isinstance(tid, str) or tid not in all_snapshots:
                            incomplete = True
                            continue
                        if tid not in in_scope_team_ids:
                            page_deleted.add(f"comment:{cid}")
                            continue
                        comment_doc = _build_comment_doc(
                            comment,
                            issue=parent_issue,
                            team_snap=all_snapshots[tid],
                            slug=cfg.workspace_slug,
                        )
                        if comment_doc is not None and comment_doc.external_id is not None:
                            page_upserts[comment_doc.external_id] = comment_doc

                # Re-examine descendants of every changed team within budget
                # (ADR-0019 §3 cascade).
                refetch_budget = _CASCADE_REFETCH_BUDGET
                for tid in sorted(refetch_team_ids):
                    refetched, used, complete = await cls._refetch_team_descendants(
                        run.http,
                        tid,
                        all_snapshots=all_snapshots,
                        cfg=cfg,
                        tenant_principal=ctx.tenant_principal,
                        budget=refetch_budget,
                    )
                    refetch_budget -= used
                    for doc in refetched:
                        if doc.external_id is not None and doc.external_id not in page_deleted:
                            page_upserts[doc.external_id] = doc
                    if not complete:
                        incomplete = True

            # Deletions win if an item was marked both deleted and upserted.
            for ext_id in page_deleted:
                page_upserts.pop(ext_id, None)

            next_cursor = _format_cursor(high_water) if terminal else _format_cursor(since_dt)
            yield SyncPage(
                upserts=tuple(page_upserts.values()),
                deleted_external_ids=frozenset(page_deleted),
                next_cursor=next_cursor,
                stale_scope_ids=frozenset(page_stale),
                integrity=PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE,
            )
            if terminal:
                return
            page_after = next_after

    @classmethod
    async def _refetch_team_descendants(
        cls,
        http: httpx.AsyncClient,
        team_id: str,
        *,
        all_snapshots: Mapping[str, _TeamSnapshot],
        cfg: _LinearConfig,
        tenant_principal: str,
        budget: int,
    ) -> tuple[list[FetchedDoc], int, bool]:
        """Re-examine a changed team's descendants within ``budget`` (ADR-0019 §3).

        Returns ``(docs, examined_count, complete)``. Enumeration failure or
        budget exhaustion returns ``complete=False`` so the caller emits
        ``PageIntegrity.INCOMPLETE`` and the framework fails closed source-wide.
        """
        team_snap = all_snapshots.get(team_id)
        if team_snap is None:
            return [], 0, False
        docs: list[FetchedDoc] = []
        used = 0
        try:
            issues = await api.list_issues(http, team_id=team_id)
            projects = (
                await api.list_projects(http, team_id=team_id) if cfg.include_projects else []
            )
            cycles = await api.list_cycles(http, team_id=team_id) if cfg.include_cycles else []
        except ConnectorError:
            return [], used, False

        for issue in issues:
            if _is_deleted_item(issue):
                continue
            if used >= budget:
                return docs, used, False
            used += 1
            raw_comments = _resolved_comments_of(issue)
            active_comments = [c for c in raw_comments if not _is_deleted_item(c)]
            issue_doc = _build_issue_doc(
                issue,
                team_snap=team_snap,
                active_comments=active_comments if cfg.include_comments else (),
                slug=cfg.workspace_slug,
            )
            if issue_doc is not None:
                docs.append(issue_doc)
            if cfg.include_comments:
                for comment in active_comments:
                    comment_doc = _build_comment_doc(
                        comment,
                        issue=issue,
                        team_snap=team_snap,
                        slug=cfg.workspace_slug,
                    )
                    if comment_doc is not None:
                        docs.append(comment_doc)

        for project in projects:
            if _is_deleted_item(project):
                continue
            if used >= budget:
                return docs, used, False
            used += 1
            proj_doc = _build_project_doc(
                project,
                team_snapshots=all_snapshots,
                tenant_principal=tenant_principal,
                slug=cfg.workspace_slug,
            )
            if proj_doc is not None:
                docs.append(proj_doc)

        for cycle in cycles:
            if _is_deleted_item(cycle):
                continue
            if used >= budget:
                return docs, used, False
            used += 1
            cycle_doc = _build_cycle_doc(cycle, team_snap=team_snap, slug=cfg.workspace_slug)
            if cycle_doc is not None:
                docs.append(cycle_doc)

        return docs, used, True


__all__ = ("LinearConnector",)
