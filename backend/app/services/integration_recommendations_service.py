"""Approved connector & MCP server recommendations (spec 0058, issue #1018).

The use-case behind ``POST /recommendations/integrations`` (ADR-0004: the router
calls exactly this one service). It decides **what the caller may be offered** and
hands the pure matcher in :mod:`app.domain.integration_recommendations` only those
candidates:

* **Approved connectors** — registered (:mod:`app.connectors.registry`), present in
  the curated catalog, and, when managed (OAuth), backed by a deployment OAuth app
  with a non-blank client id *and* secret. A spec that cannot be resolved counts as
  unapproved (fail-closed). Status per type comes from the sources the caller can
  see (their own, plus tenant-level managed sources — the same rule as
  ``SourcesService._visible``).
* **Usable MCP servers** — only the caller's own ``enabled`` + ``ready`` servers in
  the caller's tenant (``McpServerRepository.list_enabled_for_owner``, #575), so a
  foreign-tenant (INV-1), other-user (INV-2), disabled, pending or errored server
  never loads. Every discovered tool passes the tenant's effective tool policy
  (``effective_tool_decision``, #576): a disabled tool is ignored.

**No network, no side effects.** Nothing here resolves a host, opens a connection,
probes an MCP server or fetches a URL from the task text; nothing is installed or
linked. The only write is the ``integration.recommended`` audit event (INV-6),
which carries a task hash — never the task text — and commits with the request.

**Scope ids (INV-1/INV-2).** Every ``connected_source_ids`` entry must be visible
to the caller; an invisible one records a durable ``permission.denied`` and is a
404 (existence non-disclosure), via the canonical denial context.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.connectors.base import get_oauth_spec
from app.connectors.oauth import REAUTHORIZE_REQUIRED
from app.connectors.registry import get_connector, registered_types
from app.core.errors import NotFoundError, ValidationError
from app.core.logging import get_logger
from app.db.repositories import (
    McpServerRepository,
    SourceRepository,
    TenantToolPolicyRepository,
)
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AuditOutcome, McpServer, Role, SourceStatus
from app.domain.integration_recommendations import (
    CONNECTOR_CATALOG,
    MAX_LIMIT,
    MAX_SCOPE_SOURCE_IDS,
    MAX_TOOLS_PER_SERVER,
    TASK_MAX_CHARS,
    ApprovalStatus,
    ConnectionIssue,
    ConnectorCatalogEntry,
    McpServerCandidate,
    McpToolCandidate,
    Recommendation,
    TaskTokens,
    analyze_task,
    connector_recommendation,
    match_connector,
    match_mcp_server,
    mcp_recommendation,
    rank,
)
from app.services.audit import AuditSink, PermissionDeniedContext, audited_resource
from app.services.tool_policy_service import effective_tool_decision
from app.services.tools.mcp_bridge import discovered_tool_metadata

log = get_logger(__name__)

_ATTEMPTED_ACTION = "integration.recommend"
_AUDIT_RESOURCE_TYPE = "integration_recommendation"

# A visible source in one of these states is a live connection (spec 0058 §4).
_HEALTHY = frozenset({SourceStatus.PENDING, SourceStatus.SYNCING, SourceStatus.READY})


@dataclass(frozen=True, slots=True)
class ApprovedConnector:
    """A connector type the deployment has approved for recommendation."""

    entry: ConnectorCatalogEntry
    managed: bool
    scopes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class IntegrationRecommendationResult:
    """The ranked recommendations plus the id of the audit event that recorded them."""

    recommendation_id: UUID
    items: list[Recommendation]


def approved_connectors() -> list[ApprovedConnector]:
    """Every registered, catalogued, deployment-approved connector type (sorted).

    Fail-closed: an uncatalogued type, a managed type whose OAuth app is missing
    either half of its registration, or a spec that raises while resolving (e.g.
    a required instance host is unset) is excluded. Reads only in-process config;
    the client id/secret are inspected for presence and never leave this function.
    """
    approved: list[ApprovedConnector] = []
    for connector_type in sorted(registered_types()):
        entry = CONNECTOR_CATALOG.get(connector_type)
        if entry is None:
            continue
        try:
            spec = get_oauth_spec(get_connector(connector_type))
        except Exception:  # noqa: BLE001 — any resolution fault fails closed
            log.info("integration_recommendations.connector_unresolvable", type=connector_type)
            continue
        if spec is None:
            approved.append(ApprovedConnector(entry=entry, managed=False, scopes=()))
            continue
        if not (spec.client_id.strip() and spec.client_secret.strip()):
            continue
        approved.append(ApprovedConnector(entry=entry, managed=True, scopes=tuple(spec.scopes)))
    return approved


def _connection(
    states: Sequence[tuple[SourceStatus, str | None]],
) -> tuple[bool, ConnectionIssue | None]:
    """Collapse the visible sources of one type into (connected, issue)."""
    if any(status in _HEALTHY for status, _ in states):
        return True, None
    issues: set[ConnectionIssue] = set()
    for status, last_error in states:
        if status is SourceStatus.ERROR:
            issues.add(
                ConnectionIssue.REAUTHORIZE_REQUIRED
                if last_error == REAUTHORIZE_REQUIRED
                else ConnectionIssue.CONNECTION_FAILED
            )
        elif status is SourceStatus.PENDING_AUTH:
            issues.add(ConnectionIssue.CONSENT_PENDING)
    for issue in (
        ConnectionIssue.REAUTHORIZE_REQUIRED,
        ConnectionIssue.CONNECTION_FAILED,
        ConnectionIssue.CONSENT_PENDING,
    ):
        if issue in issues:
            return False, issue
    return False, None


def _schema_properties(raw_tool: dict[str, object]) -> tuple[str, ...]:
    """Top-level input-schema property names of a discovered tool (untrusted JSON)."""
    schema = raw_tool.get("input_schema")
    if not isinstance(schema, dict):
        return ()
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return ()
    return tuple(str(key) for key in list(properties)[:MAX_TOOLS_PER_SERVER])


class IntegrationRecommendationService:
    """Recommend approved connectors and usable MCP servers for one principal.

    Constructed per request with the token-derived tenant/user/roles (never request
    input), the request's audit sink, and the mandatory denial context.
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        user_id: UUID,
        roles: tuple[Role, ...],
        audit: AuditSink,
        denials: PermissionDeniedContext,
        request_id: str,
        source_ip: str,
    ) -> None:
        denials.assert_user(tenant_id, user_id)
        self._sources = SourceRepository(session, tenant_id)
        self._mcp_servers = McpServerRepository(session, tenant_id)
        self._policies = TenantToolPolicyRepository(session, tenant_id)
        self._user_id = user_id
        self._is_admin = Role.ADMIN in roles
        self._audit = audit
        self._denials = denials
        self._request_id = request_id
        self._source_ip = source_ip

    @audited_resource(_ATTEMPTED_ACTION, "source", None)
    async def recommend(
        self,
        *,
        task: str,
        connected_source_ids: Sequence[UUID] = (),
        limit: int,
    ) -> IntegrationRecommendationResult:
        """Rank approved integrations for ``task`` and audit the result (spec 0058).

        Raises:
            ValidationError: blank/oversized task, too many scope ids, or an
                out-of-range limit (422, INV-8 — defence in depth behind the router).
            NotFoundError: a scope source id the caller cannot see (404, INV-1/INV-2;
                a durable ``permission.denied`` is recorded first).
        """
        text = task.strip()
        if not text or len(task) > TASK_MAX_CHARS:
            raise ValidationError("task must be 1-2000 non-blank characters.", code="invalid_task")
        if len(connected_source_ids) > MAX_SCOPE_SOURCE_IDS:
            raise ValidationError("too many connected_source_ids.", code="invalid_scope")
        if not 1 <= limit <= MAX_LIMIT:
            raise ValidationError("limit must be between 1 and 20.", code="invalid_limit")

        approved = approved_connectors()
        managed_types = {c.entry.type for c in approved if c.managed}
        scope_ids = list(dict.fromkeys(connected_source_ids))
        in_scope_types = await self._resolve_scope(scope_ids)

        tokens = analyze_task(text)
        connectors = await self._connector_recommendations(
            tokens, approved, managed_types, in_scope_types
        )
        servers = await self._mcp_candidates()
        mcp = [
            mcp_recommendation(match)
            for server in servers
            if (match := match_mcp_server(server, tokens)) is not None
        ]
        ranked = rank([*connectors, *mcp], limit=limit)

        recommendation_id = uuid4()
        await self._audit.emit(
            action=AuditAction.INTEGRATION_RECOMMENDED,
            actor=AuditActor.user(self._user_id),
            resource_type=_AUDIT_RESOURCE_TYPE,
            resource_id=str(recommendation_id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "task_sha256": hashlib.sha256(task.encode("utf-8")).hexdigest(),
                "task_chars": len(task),
                "in_scope_source_count": len(scope_ids),
                "candidate_connector_count": len(approved),
                "candidate_mcp_server_count": len(servers),
                "returned": [
                    {
                        "kind": item.kind.value,
                        "id": item.id,
                        "approval_status": item.approval_status.value,
                        "score": item.score,
                    }
                    for item in ranked
                ],
            },
        )
        return IntegrationRecommendationResult(recommendation_id=recommendation_id, items=ranked)

    # --- internals ------------------------------------------------------------

    async def _resolve_scope(self, source_ids: Sequence[UUID]) -> set[str]:
        """The connector types of the caller-visible in-scope sources, else 404.

        Visible = in the caller's tenant (the repository) and either owned by the
        caller or of a managed (tenant-level) type. Anything else — missing,
        foreign-tenant, another user's web source — is denied identically.
        """
        types: set[str] = set()
        for source_id in source_ids:
            source = await self._sources.get(source_id)
            visible = source is not None and (
                source.owner_id == self._user_id or self._is_managed_type(source.type)
            )
            if source is None or not visible:
                await self._denials.emit(
                    resource_type="source",
                    resource_id=str(source_id),
                    attempted_action=_ATTEMPTED_ACTION,
                    reason="not_visible",
                )
                raise NotFoundError("Source not found.", code="source_not_found")
            types.add(source.type)
        return types

    @staticmethod
    def _is_managed_type(source_type: str) -> bool:
        """Whether a type is a managed (OAuth) connector, regardless of approval."""
        try:
            return get_oauth_spec(get_connector(source_type)) is not None
        except Exception:  # noqa: BLE001 — any resolution fault fails closed
            return False

    async def _connector_recommendations(
        self,
        tokens: TaskTokens,
        approved: Sequence[ApprovedConnector],
        managed_types: set[str],
        in_scope_types: set[str],
    ) -> list[Recommendation]:
        matches = [
            (connector, match)
            for connector in approved
            if connector.entry.type not in in_scope_types
            and (match := match_connector(connector.entry, tokens)) is not None
        ]
        if not matches:
            return []
        by_type: dict[str, list[tuple[SourceStatus, str | None]]] = {}
        for source_type, status, last_error in await self._sources.list_connection_states(
            self._user_id, managed_types=managed_types
        ):
            by_type.setdefault(source_type, []).append((status, last_error))
        recommendations: list[Recommendation] = []
        for connector, match in matches:
            connected, issue = _connection(by_type.get(connector.entry.type, []))
            if connected:
                approval_status = ApprovalStatus.CONNECTED
            elif not connector.managed or self._is_admin:
                approval_status = ApprovalStatus.AVAILABLE
            else:
                approval_status = ApprovalStatus.ADMIN_REQUIRED
            recommendations.append(
                connector_recommendation(
                    match,
                    approval_status=approval_status,
                    connection_issue=issue,
                    scopes=connector.scopes,
                )
            )
        return recommendations

    async def _mcp_candidates(self) -> list[McpServerCandidate]:
        """The caller's own enabled+ready servers with their tenant-enabled tools."""
        servers: list[McpServer] = await self._mcp_servers.list_enabled_for_owner(self._user_id)
        if not servers:
            return []
        overrides = {policy.tool_name: policy for policy in await self._policies.list_all()}
        raw_tools: dict[tuple[UUID, str], dict[str, object]] = {}
        for server in servers:
            for raw in server.discovered_tools[:MAX_TOOLS_PER_SERVER]:
                if isinstance(raw, dict):
                    raw_tools.setdefault((server.id, str(raw.get("name", "")).strip()), raw)
        tools_by_server: dict[UUID, list[McpToolCandidate]] = {}
        for meta in discovered_tool_metadata(servers):
            decision = effective_tool_decision(
                tool_name=meta.name,
                override=overrides.get(meta.name),
                registry_requires_approval=meta.requires_approval,
            )
            if not decision.enabled:
                continue
            tools_by_server.setdefault(meta.server_id, []).append(
                McpToolCandidate(
                    name=meta.name,
                    raw_name=meta.raw_name,
                    description=meta.description,
                    schema_properties=_schema_properties(
                        raw_tools.get((meta.server_id, meta.raw_name), {})
                    ),
                    usable_now=not decision.requires_approval,
                )
            )
        return [
            McpServerCandidate(
                id=str(server.id),
                name=server.name,
                tools=tuple(tools_by_server[server.id]),
            )
            for server in servers
            if tools_by_server.get(server.id)
        ]


__all__ = [
    "ApprovedConnector",
    "IntegrationRecommendationResult",
    "IntegrationRecommendationService",
    "approved_connectors",
]
