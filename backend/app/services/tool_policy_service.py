"""Admin tool-governance use-cases (issue #223) — the per-tenant tool policy.

The orchestration behind the ``/admin/tool-policy`` GET/PATCH surface (ADR-0004:
``services/`` composes adapters; the router calls exactly one service). It reads
and writes the per-tenant **tool policy** — for each registered tool, whether it
is ``enabled`` for the tenant and whether an invocation still
``requires_approval`` — the policy the runner's :class:`PolicyApprovalGate`
consults at invoke time. This is the unlock for ``run_python`` (#231) and any
write-tier tool: a ``requires_approval`` tool stays denied until an admin here
enables AND pre-approves it (``enabled=true`` + ``requires_approval=false``).

Deny-by-default (spec 0004 §2.5 / mission filter #3): the source of truth is the
tool **registry** (the built-in defaults), overlaid with the tenant's stored
overrides. A tool with no override row shows its built-in default flags (a
``requires_approval`` tool is off until an admin acts) and is marked
``is_default=True``. The write validates ``tool_name`` against the registry — an
unknown tool is a **422** (INV-8), so no free-text tool can be stored.

Role gating (admin-only, INV-5) is enforced one layer up by the ``/admin`` router's
``require_roles(Role.ADMIN)`` dependency; a member/non-admin never reaches this
service (403). Tenant binding (spec 0004 §2.3): the tenant id is the one the
router resolved from the caller's token, never request input (INV-1). The write is
a reversible, tenant-scoped **T1** governance action, audited here
(``tool_policy.updated``, INV-6).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ValidationError
from app.db.repositories import (
    AuditEventRepository,
    McpServerRepository,
    TenantToolPolicyRepository,
)
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AuditOutcome, McpServer, TenantToolPolicy
from app.services.audit import AuditSink
from app.services.tools.mcp_bridge import discovered_tool_metadata, is_mcp_tool_name
from app.services.tools.registry import all_tools, has_tool

DATABASE_DRAFT_TOOL = "draft_database_query"


@dataclass(frozen=True, slots=True)
class EffectiveToolDecision:
    """The ONE effective governance decision for a tool in a tenant (#576).

    Admin's policy listing, the chat runtime's offered/executable set, and
    the approval gate all derive from :func:`effective_tool_decision`, so
    the three can never disagree again (the #576 divergence: Admin showed
    ``write_file`` enabled/approval-off, the runtime still offered a
    tenant-disabled tool, and the gate denied a no-override T1 tool as
    ``tool_policy_absent``).

    ``enabled`` / ``requires_approval`` are the effective flags; ``is_default``
    says no admin override row exists. The registry default is: enabled,
    with the tool's own ``requires_approval`` flag (False for T0/T1 such as
    ``write_file`` — a T1 internal write needs no extra approval, spec 0004
    §2.5; True for T2+, which therefore stays denied until an admin
    pre-approves it — INV-7 semantics unchanged).
    """

    tool_name: str
    enabled: bool
    requires_approval: bool
    is_default: bool


def effective_tool_decision(
    *,
    tool_name: str,
    override: TenantToolPolicy | None,
    registry_requires_approval: bool,
) -> EffectiveToolDecision:
    """Resolve one tool's effective decision from its optional override (#576).

    Pure and shared: no override ⇒ the registry default Admin displays
    (enabled; approval only if the tool itself requires it). An override
    wins on both flags.
    """
    if override is None:
        return EffectiveToolDecision(
            tool_name=tool_name,
            enabled=True,
            requires_approval=registry_requires_approval,
            is_default=True,
        )
    return EffectiveToolDecision(
        tool_name=tool_name,
        enabled=override.enabled,
        requires_approval=override.requires_approval,
        is_default=False,
    )


@dataclass(frozen=True, slots=True)
class ToolPolicyEntryView:
    """The effective governance for one registered tool in this tenant (issue #223).

    ``description`` / ``risk_tier`` / ``read_only`` are the tool's static registry
    metadata (for display). ``enabled`` / ``requires_approval`` are the effective
    flags — the admin override if one exists, else the tool's built-in default.
    ``is_default`` says whether no override exists (so the UI can show "default"). A
    gated tool executes only when ``enabled and not requires_approval`` (the admin
    pre-approved it); otherwise the approval gate denies it (deny-by-default).

    ``description`` is the registry's model-facing summary; the member-readable
    ``GET /tools`` catalogue (issue #505) surfaces it so the assistant builder can
    label a tool honestly instead of carrying a hardcoded stub. The admin
    ``/admin/tool-policy`` response does not include it (that surface is a
    governance table, not a picker).
    """

    tool_name: str
    risk_tier: str
    read_only: bool
    enabled: bool
    requires_approval: bool
    is_default: bool
    description: str = ""


class ToolPolicyService:
    """Read/write the per-tenant tool-governance policy for one tenant (issue #223).

    Constructed per-request with the session and the resolved ``tenant_id`` (from
    the token, never request input). Role gating (admin-only, INV-5) is the
    ``/admin`` router's ``require_roles`` dependency; this service is only reached
    once that gate has passed. The read merges the registry defaults with the
    tenant's stored overrides; the write validates the tool name against the
    registry, upserts the override, and audits it.
    """

    def __init__(self, session: AsyncSession, *, tenant_id: UUID) -> None:
        self._session = session
        self._tenant_id = tenant_id
        self._policies = TenantToolPolicyRepository(session, tenant_id)
        self._mcp_servers = McpServerRepository(session, tenant_id)

    async def list_policy(self, *, include_dedicated: bool = True) -> list[ToolPolicyEntryView]:
        """The full per-tenant tool policy: static tools + enabled, ready tenant MCP tools.

        The static registry plus this tenant's enabled, ready MCP discoveries form the
        source of truth for *which* tools exist and their built-in defaults; the
        tenant's stored overrides take precedence where present. Deterministically
        ordered by tool name. Tenant-scoped (INV-1).
        """
        overrides = {p.tool_name: p for p in await self._policies.list_all()}
        mcp_servers = await self._mcp_servers.list_enabled_for_tenant()
        return [
            self._entry(row, overrides)
            for row in _merged_rows(include_dedicated=include_dedicated, mcp_servers=mcp_servers)
        ]

    async def list_catalog(self, *, owner_id: UUID) -> list[ToolPolicyEntryView]:
        """The member-readable tool catalog for ``GET /tools`` (#505, #575).

        Merges the static chat-tool registry with ``owner_id``'s own **enabled,
        ready** MCP servers' discovered tools in this tenant (INV-1 tenant-scoped,
        INV-2 owner-scoped), overlaid with this tenant's effective admin policy
        overrides. Disabled, unhealthy, non-owned, and cross-tenant MCP servers are
        excluded fail-closed. Deterministically ordered by tool name.
        """
        overrides = {p.tool_name: p for p in await self._policies.list_all()}
        mcp_servers = await self._mcp_servers.list_enabled_for_owner(owner_id)
        return [
            self._entry(row, overrides)
            for row in _merged_rows(include_dedicated=False, mcp_servers=mcp_servers)
        ]

    async def _is_known_tenant_tool(self, tool_name: str) -> bool:
        """Whether ``tool_name`` is a governable static, dedicated, or tenant MCP tool."""
        if tool_name == DATABASE_DRAFT_TOOL or has_tool(tool_name):
            return True
        if not is_mcp_tool_name(tool_name):
            return False
        mcp_servers = await self._mcp_servers.list_enabled_for_tenant()
        return any(meta.name == tool_name for meta in discovered_tool_metadata(mcp_servers))

    async def set_policy(
        self,
        *,
        tool_name: str,
        enabled: bool,
        requires_approval: bool,
        actor_id: UUID,
        request_id: str,
        source_ip: str,
    ) -> list[ToolPolicyEntryView]:
        """Set the tenant's per-tenant flags for one registered or tenant MCP tool (#223, #575).

        A reversible, tenant-scoped **T1** governance write: validates ``tool_name``
        against the static registry and this tenant's enabled, ready MCP discoveries
        (an unknown, disabled, unhealthy, or cross-tenant tool is a **422**, INV-1/INV-8
        — no free-text tool can be stored), upserts the override, and audits
        ``tool_policy.updated`` (INV-6). Turning a gated tool's ``requires_approval``
        to ``False`` while ``enabled`` is the admin pre-approval that lets the approval
        gate execute it (the ``run_python`` and T2 MCP unlock). Returns the full
        resulting policy (a read-back).
        """
        if not await self._is_known_tenant_tool(tool_name):
            # Deny-by-default: an unknown or foreign tool name cannot be stored (INV-8).
            raise ValidationError(f"Unknown tool: {tool_name!r}.", code="unknown_tool")
        await self._policies.upsert(
            tool_name=tool_name,
            enabled=enabled,
            requires_approval=requires_approval,
            updated_by=actor_id,
        )
        # Audit the governance write (INV-6 / mission filter #4) — who set which
        # tool's flags to what, so the switch the approval gate consults is
        # attributable after the fact.
        audit = AuditSink(AuditEventRepository(self._session, self._tenant_id))
        await audit.emit(
            action=AuditAction.TOOL_POLICY_UPDATED,
            actor=AuditActor.user(actor_id),
            resource_type="tool",
            resource_id=tool_name,
            outcome=AuditOutcome.ALLOWED,
            request_id=request_id,
            source_ip=source_ip,
            metadata={
                "tool_name": tool_name,
                "enabled": enabled,
                "requires_approval": requires_approval,
            },
        )
        return await self.list_policy()

    def _entry(
        self,
        row: _RegistryRow,
        overrides: dict[str, TenantToolPolicy],
    ) -> ToolPolicyEntryView:
        """Project one tool + its optional override into the effective view.

        No override ⇒ the tool's built-in defaults (a read-only tool is enabled by
        default; a gated tool keeps its ``requires_approval`` default, i.e. denied),
        marked ``is_default=True``. An override wins on both flags.
        """
        decision = effective_tool_decision(
            tool_name=row.tool_name,
            override=overrides.get(row.tool_name),
            registry_requires_approval=row.requires_approval,
        )
        return ToolPolicyEntryView(
            tool_name=row.tool_name,
            risk_tier=row.risk_tier,
            read_only=row.read_only,
            enabled=decision.enabled,
            requires_approval=decision.requires_approval,
            is_default=decision.is_default,
            description=row.description,
        )


@dataclass(frozen=True, slots=True)
class _RegistryRow:
    """One tool's static registry metadata, free of the adapter-bound definition."""

    tool_name: str
    risk_tier: str
    read_only: bool
    requires_approval: bool
    description: str


def _registry_rows(*, include_dedicated: bool) -> list[_RegistryRow]:
    """The registry's static per-tool metadata rows, sorted by tool name.

    Localizes the registry read so :meth:`ToolPolicyService.list_policy` iterates a
    plain record rather than the adapter-bound ``ToolDefinition`` — the service stays
    free of the tool-platform's handler/schema surface.
    """
    rows = [
        _RegistryRow(
            tool_name=defn.name,
            risk_tier=defn.risk_tier.value,
            read_only=defn.read_only,
            requires_approval=defn.requires_approval,
            description=defn.description,
        )
        for defn in all_tools()
    ]
    if include_dedicated:
        rows.append(
            _RegistryRow(
                tool_name=DATABASE_DRAFT_TOOL,
                risk_tier="T0",
                read_only=True,
                requires_approval=False,
                description="Draft a read-only SQL query in the Databases workspace.",
            )
        )
    return sorted(rows, key=lambda row: row.tool_name)


def _mcp_rows(mcp_servers: Sequence[McpServer]) -> list[_RegistryRow]:
    """Project runnable MCP servers' discovered tools into uniform catalog/policy rows."""
    return [
        _RegistryRow(
            tool_name=meta.name,
            risk_tier=meta.risk_tier.value,
            read_only=meta.read_only,
            requires_approval=meta.requires_approval,
            description=meta.description,
        )
        for meta in discovered_tool_metadata(mcp_servers)
    ]


def _merged_rows(
    *, include_dedicated: bool, mcp_servers: Sequence[McpServer]
) -> list[_RegistryRow]:
    """Merge static registry rows with runnable MCP tool rows, collision-free and sorted."""
    by_name: dict[str, _RegistryRow] = {
        row.tool_name: row for row in _registry_rows(include_dedicated=include_dedicated)
    }
    for row in _mcp_rows(mcp_servers):
        by_name.setdefault(row.tool_name, row)
    return [by_name[name] for name in sorted(by_name)]


__all__ = [
    "DATABASE_DRAFT_TOOL",
    "EffectiveToolDecision",
    "ToolPolicyEntryView",
    "ToolPolicyService",
    "effective_tool_decision",
]
