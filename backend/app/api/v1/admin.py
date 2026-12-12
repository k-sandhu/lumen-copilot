"""Admin routes — read-mostly /admin/* governance surfaces (issue #87).

Contract-first: shapes match ``contracts/openapi.yaml`` (``MemberList`` /
``ModelGovernance`` / ``RiskTierList`` and their items). Routers validate in →
call **one** service → shape out (ADR-0004): all orchestration (the members
query + cursor codec, the model-registry projection, the static risk-tier
reference) lives in :class:`~app.services.admin_service.AdminService`; this layer
only (de)serialises.

**Role gating (INV-5).** Every /admin/* route is **admin-only**. The gate is a
*router-level* dependency — ``require_roles(Role.ADMIN)`` (spec 0004 §2.3: role
checks live in ``services/``; this delegates to ``auth_service.require_role``) —
so it runs on **every** path under this router before any handler body. A
non-admin (member or security) gets a **403**; an unauthenticated caller gets a
**401** first (``current_user``, INV-4). The negative test asserts both on every
path.

**Tenancy (INV-1).** ``GET /admin/members`` is scoped to the caller's own tenant
(``current_tenant`` — the token, never request input); another tenant's members
are never returned. Model governance and the risk tiers are tenant-agnostic
reference data (the same for every tenant), so they need only the role gate.

**Read-before-write (spec 0004 §2.5).** The governance surfaces (members, model
governance, risk tiers) are read-only — the admin console reflects governance, it
never changes it. The one write is ``PATCH /admin/settings`` (issue #148): a
reversible, tenant-scoped **T1** action (spec 0004 §2.5 — "authorized owner;
audited; no extra approval") that sets a tenant's chat tool-turn budget. It is
admin-gated like every route here (INV-5) and audited in the service (INV-6); an
out-of-range value is a **422** (INV-8). No T2+ governance mutation exists.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Query, Request, Response, UploadFile, status
from pydantic import BaseModel, Field, model_validator

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    ObjectStoreDep,
    SettingsDep,
    authenticated_denial_context,
    extract_request_id,
    require_roles,
)
from app.core.errors import NotFoundError, ValidationError
from app.db.repositories import _UNSET
from app.domain.entities import (
    Assistant,
    AssistantStatus,
    AutonomyLevel,
    CertificationState,
    LlmProvider,
    Role,
    User,
)
from app.domain.tools import ApprovalMode
from app.services.admin_service import (
    AdminService,
    MemberPage,
    ModelGovernanceView,
    RiskTierView,
    TenantSettingsView,
)
from app.services.assistant_governance_service import (
    AssistantGovernanceService,
    BulkOrphanResult,
    GovernedAssistantPage,
)

# The admin-only gate runs for every route on this router (INV-5). It depends on
# ``current_user`` underneath, so an unauthenticated caller is a 401 (INV-4)
# before the role check, and a wrong-role caller is a 403.
from app.services.autonomy_policy_service import AutonomyPolicyService, AutonomyPolicyView
from app.services.llm_providers_service import (
    LlmProviderService,
    build_llm_provider_service,
)
from app.services.sandbox_policy_service import (
    SandboxPolicyService,
    SandboxPolicyView,
    SandboxRuntimeProfilesView,
)
from app.services.tool_policy_service import ToolPolicyEntryView, ToolPolicyService

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_roles(Role.ADMIN))],
)


# --- Wire models (mirror contracts/openapi.yaml) ---------------------------


class MemberResponse(BaseModel):
    """``#/components/schemas/Member`` — one roster entry.

    ``email_attested_at`` is contract-**required** (nullable): the roster always
    states each member's identity-attestation state (ADR-0019 §2), so the
    members route must NOT serialize with ``exclude_none``.
    """

    model_config = {"extra": "forbid"}

    id: UUID
    email: str
    role: list[str]
    email_attested_at: datetime | None = None


class MemberListResponse(BaseModel):
    """``#/components/schemas/MemberList`` — a cursor-paginated page of members."""

    model_config = {"extra": "forbid"}

    items: list[MemberResponse]
    next_cursor: str | None = None


class ModelGovernanceEntryResponse(BaseModel):
    """``#/components/schemas/ModelGovernanceEntry`` — one allowed model + tier."""

    model_config = {"extra": "forbid"}

    model_id: str
    tier: str
    label: str | None = None


class GovernanceTierResponse(BaseModel):
    """One governance tier (``ModelGovernance.tiers[]`` — id + description)."""

    model_config = {"extra": "forbid"}

    id: str
    description: str


class ModelGovernanceResponse(BaseModel):
    """``#/components/schemas/ModelGovernance`` — allowed models + their tiers."""

    model_config = {"extra": "forbid"}

    allowed_models: list[ModelGovernanceEntryResponse]
    tiers: list[GovernanceTierResponse]


class RiskTierResponse(BaseModel):
    """``#/components/schemas/RiskTier`` — one read-before-write risk tier."""

    model_config = {"extra": "forbid"}

    tier: str
    description: str
    approval: str


class RiskTierListResponse(BaseModel):
    """``#/components/schemas/RiskTierList`` — the T0–T3 reference."""

    model_config = {"extra": "forbid"}

    items: list[RiskTierResponse]


class TenantSettingsResponse(BaseModel):
    """``#/components/schemas/TenantSettings`` — the per-tenant admin settings."""

    model_config = {"extra": "forbid"}

    max_tool_turns: int
    max_tool_turns_is_default: bool
    # Ordered turn-failover model list (ADR-0016 §4, #413); empty = none.
    fallback_models: list[str] = []
    approval_mode: ApprovalMode | None = None
    deployment_approval_mode: ApprovalMode = ApprovalMode.AUTO_APPROVE
    effective_approval_mode: ApprovalMode = ApprovalMode.AUTO_APPROVE


class TenantSettingsUpdateRequest(BaseModel):
    """``#/components/schemas/TenantSettingsUpdate`` — set/clear the budget override.

    ``max_tool_turns`` is required so the intent is explicit: an int (1–50) sets
    the per-tenant override; ``null`` clears it so the system default applies. An
    out-of-band value is rejected here as a **422** (INV-8) before the service.

    ``fallback_models`` (#413) is PATCH-shaped so existing clients keep working:
    omitted/``null`` leaves the stored list unchanged; ``[]`` clears it; a list
    (≤ 3 entries) replaces it — the service validates every id against the same
    allow-list the chat send path uses and 422s on an unknown one.
    """

    model_config = {"extra": "forbid"}

    max_tool_turns: int | None = Field(ge=1, le=50)
    fallback_models: list[str] | None = Field(default=None, max_length=3)
    approval_mode: ApprovalMode | None = None


class ToolPolicyEntryResponse(BaseModel):
    """``#/components/schemas/ToolPolicyEntry`` — one tool's effective governance."""

    model_config = {"extra": "forbid"}

    tool_name: str
    risk_tier: str
    read_only: bool
    enabled: bool
    requires_approval: bool
    is_default: bool


class ToolPolicyResponse(BaseModel):
    """``#/components/schemas/ToolPolicy`` — the per-tenant tool-governance policy."""

    model_config = {"extra": "forbid"}

    items: list[ToolPolicyEntryResponse]


class ToolPolicyUpdateRequest(BaseModel):
    """``#/components/schemas/ToolPolicyUpdate`` — set one tool's per-tenant flags.

    Both flags are required so the stored override is explicit; the tool name is
    validated against the registry in the service (an unknown tool → 422, INV-8).
    """

    model_config = {"extra": "forbid"}

    tool_name: str = Field(min_length=1)
    enabled: bool
    requires_approval: bool


class SandboxPolicyResponse(BaseModel):
    """``#/components/schemas/SandboxPolicy`` — the effective per-tenant sandbox policy."""

    model_config = {"extra": "forbid"}

    enabled: bool
    allowed_packages: list[str]
    denied_packages: list[str]
    egress_allowed: bool
    egress_allowlist: list[str]
    max_runtime_s: int
    max_memory_mb: int
    daily_runtime_cap_s: int
    max_concurrency: int
    is_default: bool
    max_runtime_s_ceiling: int
    max_memory_mb_ceiling: int
    daily_runtime_cap_s_ceiling: int
    max_concurrency_ceiling: int

    cpus: float | None
    pids_limit: int | None
    output_bytes_cap: int | None
    scratch_bytes: int | None
    limits_enabled: bool
    limit_sources: dict[str, str]
    current_concurrency: int | None
    daily_runtime_used_s: int | None
    accounting_available: bool
    denial_reasons: list[str]


class SandboxRuntimePackageResponse(BaseModel):
    """One hash-pinned wheel inside a curated sandbox runtime profile (#1067)."""

    model_config = {"extra": "forbid"}

    name: str
    version: str
    filename: str
    sha256: str
    requires: list[str]
    purl: str


class SandboxRuntimeProfileResponse(BaseModel):
    """One verified immutable Python runtime profile with SBOM metadata (#1067)."""

    model_config = {"extra": "forbid"}

    profile_id: str
    aliases: list[str]
    display_name: str
    description: str
    python_version: str
    abi: str
    platform: str
    base_image: str
    image_reference: str
    allow_runtime_installs: bool
    duckdb_external_access: bool
    manifest_sha256: str
    sbom: dict[str, object]
    packages: list[SandboxRuntimePackageResponse]


class SandboxRuntimeProfilesResponse(BaseModel):
    """``#/components/schemas/SandboxRuntimeProfiles`` — Admin visibility into curated profiles."""

    model_config = {"extra": "forbid"}

    sandbox_profile: str
    active_runtime_profile: str
    active_image: str
    active_manifest_sha256: str
    profiles: list[SandboxRuntimeProfileResponse]


class SandboxPolicyUpdateRequest(BaseModel):
    """``#/components/schemas/SandboxPolicyUpdate`` — set the per-tenant sandbox policy.

    All fields required so the stored policy is explicit; the caps are positive at the
    wire (a non-positive value → 422, INV-8). The service clamps each cap DOWN to the
    deploy-wide config ceiling and strips the metadata IP from the egress allowlist (a
    per-tenant value can only narrow, never widen).
    """

    model_config = {"extra": "forbid"}

    enabled: bool
    allowed_packages: list[str]
    denied_packages: list[str]
    egress_allowed: bool
    egress_allowlist: list[str]
    max_runtime_s: int = Field(ge=1)
    max_memory_mb: int = Field(ge=1)
    daily_runtime_cap_s: int = Field(ge=1)
    max_concurrency: int = Field(ge=1)


# --- Assistant library governance (E6-6/E6-8, issue #217) -------------------


class GovernedAssistantResponse(BaseModel):
    """``#/components/schemas/GovernedAssistant`` — one library assistant + governance.

    The admin library view of an assistant: identity + owner + lifecycle status plus
    the governance axis (certification / featured / category / disabled) and the
    ``owner_orphaned`` projection (owner no longer a tenant member — flag for
    reassignment, E6-8).
    """

    model_config = {"extra": "forbid"}

    id: UUID
    name: str
    description: str | None = None
    model: str | None = None
    autonomyLevel: AutonomyLevel  # noqa: N815 — contract camelCase
    owner: UUID
    backupOwner: UUID | None = None  # noqa: N815 — contract camelCase
    status: AssistantStatus
    certificationState: CertificationState  # noqa: N815 — contract camelCase
    featured: bool
    category: str | None = None
    disabledAt: datetime | None = None  # noqa: N815 — contract camelCase
    ownerOrphaned: bool  # noqa: N815 — contract camelCase
    version: int | None = None
    created_at: datetime
    updated_at: datetime


class GovernedAssistantListResponse(BaseModel):
    """``#/components/schemas/GovernedAssistantList`` — a cursor page of library assistants."""

    model_config = {"extra": "forbid"}

    items: list[GovernedAssistantResponse]
    next_cursor: str | None = None


class AssistantCertifyRequest(BaseModel):
    """``#/components/schemas/AssistantCertifyRequest`` — set the certification verdict."""

    model_config = {"extra": "forbid"}

    certificationState: CertificationState  # noqa: N815 — contract camelCase


class AssistantFeatureRequest(BaseModel):
    """``#/components/schemas/AssistantFeatureRequest`` — feature/unfeature in the library."""

    model_config = {"extra": "forbid"}

    featured: bool


class AssistantDisableRequest(BaseModel):
    """``#/components/schemas/AssistantDisableRequest`` — disable/re-enable the assistant.

    Disabling blocks it from starting a chat / schedule / run; re-enabling returns
    the head to ``draft`` (the owner must re-publish before it can run again).
    """

    model_config = {"extra": "forbid"}

    disabled: bool


class AssistantOwnershipTransferRequest(BaseModel):
    """``#/components/schemas/AssistantOwnershipTransferRequest`` — reassign the owner.

    The new owner must be a distinct member of the tenant (else 422). Used to rescue
    an orphaned assistant (owner deprovisioned) by handing it to a live owner.
    """

    model_config = {"extra": "forbid"}

    newOwner: UUID  # noqa: N815 — contract camelCase


class BulkOrphanResponse(BaseModel):
    """``#/components/schemas/BulkOrphanResult`` — the outcome of a bulk orphan sweep."""

    model_config = {"extra": "forbid"}

    affected: list[UUID]
    action: str


# --- Serialisation helpers --------------------------------------------------


def _to_member(user: User) -> MemberResponse:
    return MemberResponse(
        id=user.id,
        email=user.email,
        role=[r.value for r in user.roles],
        email_attested_at=user.email_attested_at,
    )


def _to_member_list(page: MemberPage) -> MemberListResponse:
    return MemberListResponse(
        items=[_to_member(user) for user in page.items],
        next_cursor=page.next_cursor,
    )


def _to_governance(view: ModelGovernanceView) -> ModelGovernanceResponse:
    return ModelGovernanceResponse(
        allowed_models=[
            ModelGovernanceEntryResponse(model_id=e.model_id, tier=e.tier, label=e.label)
            for e in view.allowed_models
        ],
        tiers=[GovernanceTierResponse(id=t.id, description=t.description) for t in view.tiers],
    )


def _to_risk_tiers(tiers: list[RiskTierView]) -> RiskTierListResponse:
    return RiskTierListResponse(
        items=[
            RiskTierResponse(tier=t.tier, description=t.description, approval=t.approval)
            for t in tiers
        ]
    )


def _to_tenant_settings(view: TenantSettingsView) -> TenantSettingsResponse:
    return TenantSettingsResponse(
        max_tool_turns=view.max_tool_turns,
        max_tool_turns_is_default=view.max_tool_turns_is_default,
        fallback_models=list(view.fallback_models),
        approval_mode=view.approval_mode,
        deployment_approval_mode=view.deployment_approval_mode,
        effective_approval_mode=view.effective_approval_mode,
    )


def _to_tool_policy(entries: list[ToolPolicyEntryView]) -> ToolPolicyResponse:
    return ToolPolicyResponse(
        items=[
            ToolPolicyEntryResponse(
                tool_name=e.tool_name,
                risk_tier=e.risk_tier,
                read_only=e.read_only,
                enabled=e.enabled,
                requires_approval=e.requires_approval,
                is_default=e.is_default,
            )
            for e in entries
        ]
    )


def _to_sandbox_policy(view: SandboxPolicyView) -> SandboxPolicyResponse:
    return SandboxPolicyResponse(
        enabled=view.enabled,
        allowed_packages=list(view.allowed_packages),
        denied_packages=list(view.denied_packages),
        egress_allowed=view.egress_allowed,
        egress_allowlist=list(view.egress_allowlist),
        max_runtime_s=view.max_runtime_s,
        max_memory_mb=view.max_memory_mb,
        daily_runtime_cap_s=view.daily_runtime_cap_s,
        max_concurrency=view.max_concurrency,
        is_default=view.is_default,
        max_runtime_s_ceiling=view.max_runtime_s_ceiling,
        max_memory_mb_ceiling=view.max_memory_mb_ceiling,
        daily_runtime_cap_s_ceiling=view.daily_runtime_cap_s_ceiling,
        max_concurrency_ceiling=view.max_concurrency_ceiling,
        cpus=view.cpus,
        pids_limit=view.pids_limit,
        output_bytes_cap=view.output_bytes_cap,
        scratch_bytes=view.scratch_bytes,
        limits_enabled=view.limits_enabled,
        limit_sources=view.limit_sources,
        current_concurrency=view.current_concurrency,
        daily_runtime_used_s=view.daily_runtime_used_s,
        accounting_available=view.accounting_available,
        denial_reasons=list(view.denial_reasons),
    )


def _to_sandbox_runtime_profiles(
    view: SandboxRuntimeProfilesView,
) -> SandboxRuntimeProfilesResponse:
    return SandboxRuntimeProfilesResponse(
        sandbox_profile=view.sandbox_profile,
        active_runtime_profile=view.active_runtime_profile,
        active_image=view.active_image,
        active_manifest_sha256=view.active_manifest_sha256,
        profiles=[
            SandboxRuntimeProfileResponse(
                profile_id=profile.profile_id,
                aliases=list(profile.aliases),
                display_name=profile.display_name,
                description=profile.description,
                python_version=profile.python_version,
                abi=profile.abi,
                platform=profile.platform,
                base_image=profile.base_image,
                image_reference=profile.image_reference,
                allow_runtime_installs=profile.allow_runtime_installs,
                duckdb_external_access=profile.duckdb_external_access,
                manifest_sha256=profile.manifest_sha256,
                sbom=dict(profile.sbom),
                packages=[
                    SandboxRuntimePackageResponse(
                        name=pkg.name,
                        version=pkg.version,
                        filename=pkg.filename,
                        sha256=pkg.sha256,
                        requires=list(pkg.requires),
                        purl=pkg.purl,
                    )
                    for pkg in profile.packages
                ],
            )
            for profile in view.profiles
        ],
    )


def _to_governed_assistant(assistant: Assistant) -> GovernedAssistantResponse:
    return GovernedAssistantResponse(
        id=assistant.id,
        name=assistant.name,
        description=assistant.description,
        model=assistant.model,
        autonomyLevel=assistant.autonomy_level,
        owner=assistant.owner_id,
        backupOwner=assistant.backup_owner_id,
        status=assistant.status,
        certificationState=assistant.certification_state,
        featured=assistant.featured,
        category=assistant.category,
        disabledAt=assistant.disabled_at,
        ownerOrphaned=assistant.owner_orphaned,
        version=assistant.current_version,
        created_at=assistant.created_at,
        updated_at=assistant.updated_at,
    )


def _to_governed_list(page: GovernedAssistantPage) -> GovernedAssistantListResponse:
    return GovernedAssistantListResponse(
        items=[_to_governed_assistant(a) for a in page.items],
        next_cursor=page.next_cursor,
    )


def _to_bulk_orphan(result: BulkOrphanResult) -> BulkOrphanResponse:
    return BulkOrphanResponse(affected=list(result.affected), action=result.action)


# --- Routes -----------------------------------------------------------------


@router.get("/members", response_model=MemberListResponse)
async def list_members(
    session: DbSession,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> MemberListResponse:
    """The caller's tenant's members and their roles (admin only; tenant-scoped).

    Cursor-paginated, stable order. Admin-only via the router gate (INV-5);
    tenant-scoped via ``current_tenant`` (INV-1). A malformed cursor → 422
    (INV-8), raised in the service. NOT serialized with ``exclude_none``: the
    contract requires (nullable) ``email_attested_at`` on every member and
    admits a null ``next_cursor``.
    """
    service = AdminService(session, tenant_id=tenant_id, settings=settings)
    page = await service.list_members(cursor=cursor, limit=limit)
    return _to_member_list(page)


@router.post("/members/{member_id}/attest-identity", response_model=MemberResponse)
async def attest_member_identity(
    member_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> MemberResponse:
    """Attest a member's email identity for connector-ACL mapping (ADR-0019 §2).

    Admin-only via the router gate (INV-5); tenant-scoped (INV-1 — a foreign or
    unknown member id is **404**). Idempotent; audited ``user.identity_attested``
    (INV-6) by the service. A **T1** admin write.
    """
    service = AdminService(session, tenant_id=tenant_id, settings=settings)
    attested = await service.attest_member_identity(
        member_id,
        denials=authenticated_denial_context(
            make_audit_sink,
            tenant_id=tenant_id,
            principal=principal,
            request=request,
        ),
    )
    if attested is None:
        raise NotFoundError("Member not found.")
    await session.commit()
    return _to_member(attested)


@router.get("/model-governance", response_model=ModelGovernanceResponse)
async def get_model_governance(
    session: DbSession,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
) -> ModelGovernanceResponse:
    """Which models are permitted, by governance tier (admin only).

    Drawn from the curated model registry (#47 — config), read-only. Admin-only
    via the router gate (INV-5).
    """
    service = AdminService(session, tenant_id=tenant_id, settings=settings)
    return _to_governance(service.model_governance())


@router.get("/risk-tiers", response_model=RiskTierListResponse)
async def get_risk_tiers(
    session: DbSession,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
) -> RiskTierListResponse:
    """The read-before-write risk tiers T0–T3 (admin only).

    Static reference data (spec 0004 §2.5), the same for every tenant. Admin-only
    via the router gate (INV-5).
    """
    service = AdminService(session, tenant_id=tenant_id, settings=settings)
    return _to_risk_tiers(service.risk_tiers())


@router.get("/settings", response_model=TenantSettingsResponse)
async def get_tenant_settings(
    session: DbSession,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
) -> TenantSettingsResponse:
    """The caller's tenant's admin-configurable settings (admin only; tenant-scoped).

    The effective chat tool-turn budget — the tenant's override if set, else the
    system default — plus whether the default is in force (issue #148). Admin-only
    via the router gate (INV-5); tenant-scoped via ``current_tenant`` (INV-1).
    """
    service = AdminService(session, tenant_id=tenant_id, settings=settings)
    return _to_tenant_settings(await service.get_tenant_settings())


@router.patch("/settings", response_model=TenantSettingsResponse)
async def update_tenant_settings(
    body: TenantSettingsUpdateRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
) -> TenantSettingsResponse:
    """Set or clear the tenant's chat tool-turn budget (admin only; T1, audited).

    The one /admin write (issue #148): an int (1–50) sets the per-tenant override,
    ``null`` clears it (system default). Admin-only via the router gate (INV-5);
    tenant-scoped via ``current_tenant`` (INV-1); the service audits the change
    (INV-6). An out-of-range value is a **422** at the wire model (INV-8).
    """
    service = AdminService(session, tenant_id=tenant_id, settings=settings)
    sent = body.model_fields_set
    view = await service.update_tenant_settings(
        max_tool_turns=body.max_tool_turns,
        fallback_models=body.fallback_models,
        approval_mode=body.approval_mode if "approval_mode" in sent else _UNSET,
        actor_id=principal.user_id,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    await session.commit()
    return _to_tenant_settings(view)


@router.get("/tool-policy", response_model=ToolPolicyResponse)
async def get_tool_policy(
    session: DbSession,
    tenant_id: CurrentTenant,
) -> ToolPolicyResponse:
    """The caller's tenant's tool-governance policy (admin only; tenant-scoped).

    For every registered tool: its static risk tier plus the effective per-tenant
    ``enabled`` / ``requires_approval`` flags (an admin override, else the tool's
    built-in default — deny-by-default for a ``requires_approval`` tool). Admin-only
    via the router gate (INV-5); tenant-scoped via ``current_tenant`` (INV-1).
    """
    service = ToolPolicyService(session, tenant_id=tenant_id)
    return _to_tool_policy(await service.list_policy())


@router.patch("/tool-policy", response_model=ToolPolicyResponse)
async def update_tool_policy(
    body: ToolPolicyUpdateRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
) -> ToolPolicyResponse:
    """Set the per-tenant ``enabled`` / ``requires_approval`` flags for one tool.

    A reversible, tenant-scoped **T1** governance write (issue #223): admin-only via
    the router gate (INV-5); tenant-scoped via ``current_tenant`` (INV-1); the
    service audits ``tool_policy.updated`` (INV-6) and rejects an unknown tool name
    as **422** (INV-8). Setting a gated tool's ``requires_approval`` to ``false``
    (with ``enabled`` true) is the admin pre-approval that lets the policy-driven
    approval gate execute it (the ``run_python`` unlock). Returns the full policy.
    """
    service = ToolPolicyService(session, tenant_id=tenant_id)
    entries = await service.set_policy(
        tool_name=body.tool_name,
        enabled=body.enabled,
        requires_approval=body.requires_approval,
        actor_id=principal.user_id,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    await session.commit()
    return _to_tool_policy(entries)


@router.get("/sandbox-policy", response_model=SandboxPolicyResponse)
async def get_sandbox_policy(
    session: DbSession,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
) -> SandboxPolicyResponse:
    """The caller's tenant's effective code-execution sandbox policy (admin only; #233).

    Whether code execution is enabled for the tenant, the package allow/deny lists, the
    egress posture, and the runtime / memory / quota caps — every value already clamped
    to the deploy-wide ``SANDBOX_*`` ceiling (a per-tenant policy can only narrow). No
    stored policy ⇒ deny-by-default (code exec off, caps = config ceiling,
    ``is_default=true``). Admin-only via the router gate (INV-5); tenant-scoped via
    ``current_tenant`` (INV-1).
    """
    service = SandboxPolicyService(session, tenant_id=tenant_id, settings=settings)
    return _to_sandbox_policy(await service.get_policy())


@router.patch("/sandbox-policy", response_model=SandboxPolicyResponse)
async def update_sandbox_policy(
    body: SandboxPolicyUpdateRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
) -> SandboxPolicyResponse:
    """Set the per-tenant code-execution sandbox policy (admin only; T1, audited; #233).

    Enable/disable code execution, the package allow/deny lists, the egress posture, and
    the runtime / memory / quota caps. A reversible, tenant-scoped **T1** governance
    write: admin-only via the router gate (INV-5); tenant-scoped via ``current_tenant``
    (INV-1); the service audits ``sandbox_policy.updated`` (INV-6). The write can only
    NARROW the config ceiling — a cap above the ceiling is clamped down, and the
    metadata IP is stripped from the egress allowlist (never reachable, G4). A
    non-positive cap is **422** at the wire model (INV-8). Returns the effective policy.
    """
    service = SandboxPolicyService(session, tenant_id=tenant_id, settings=settings)
    view = await service.set_policy(
        enabled=body.enabled,
        allowed_packages=tuple(body.allowed_packages),
        denied_packages=tuple(body.denied_packages),
        egress_allowed=body.egress_allowed,
        egress_allowlist=tuple(body.egress_allowlist),
        max_runtime_s=body.max_runtime_s,
        max_memory_mb=body.max_memory_mb,
        daily_runtime_cap_s=body.daily_runtime_cap_s,
        max_concurrency=body.max_concurrency,
        actor_id=principal.user_id,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    await session.commit()
    return _to_sandbox_policy(view)


@router.get("/sandbox-profiles", response_model=SandboxRuntimeProfilesResponse)
async def get_sandbox_profiles(
    session: DbSession,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
) -> SandboxRuntimeProfilesResponse:
    """Verified immutable Python runtime profiles and active deployment selection (admin only)."""
    service = SandboxPolicyService(session, tenant_id=tenant_id, settings=settings)
    return _to_sandbox_runtime_profiles(service.get_runtime_profiles())


# --- Assistant library governance (E6-6/E6-8, issue #217) -------------------


def _build_governance_service(
    *,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    request: Request,
) -> AssistantGovernanceService:
    """Assemble the per-request governance service from the identity + correlation seams."""
    return AssistantGovernanceService(
        session,
        tenant_id=tenant_id,
        actor_id=principal.user_id,
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
        ),
    )


@router.get(
    "/assistants",
    response_model=GovernedAssistantListResponse,
)
async def list_governed_assistants(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> GovernedAssistantListResponse:
    """Every assistant in the tenant with its governance state (admin only; #217).

    The admin library view (E6-6): all owners in the tenant, each item carrying its
    certification / featured / disabled state and the ``owner_orphaned`` flag (owner
    no longer a member) for reassignment (E6-8). Admin-only via the router gate
    (INV-5); tenant-scoped via ``current_tenant`` (INV-1); a malformed cursor → 422.
    """
    service = _build_governance_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    page = await service.list_all(cursor=cursor, limit=limit)
    return _to_governed_list(page)


@router.post(
    "/assistants/{assistant_id}/certify",
    response_model=GovernedAssistantResponse,
)
async def certify_assistant(
    assistant_id: UUID,
    body: AssistantCertifyRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> GovernedAssistantResponse:
    """Set an assistant's certification verdict (certify / deprecate / clear; admin only).

    Admin-only (INV-5); tenant-scoped (INV-1); audited ``assistant.certified`` /
    ``assistant.deprecated`` (INV-6). Cross-tenant/missing id → 404.
    """
    service = _build_governance_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    assistant = await service.certify(assistant_id, state=body.certificationState)
    await session.commit()
    return _to_governed_assistant(assistant)


@router.post(
    "/assistants/{assistant_id}/feature",
    response_model=GovernedAssistantResponse,
)
async def feature_assistant(
    assistant_id: UUID,
    body: AssistantFeatureRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> GovernedAssistantResponse:
    """Feature / unfeature an assistant in the library (admin only; #217).

    Admin-only (INV-5); tenant-scoped (INV-1); audited ``assistant.featured``
    (INV-6). Cross-tenant/missing id → 404.
    """
    service = _build_governance_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    assistant = await service.set_featured(assistant_id, featured=body.featured)
    await session.commit()
    return _to_governed_assistant(assistant)


@router.post(
    "/assistants/{assistant_id}/disable",
    response_model=GovernedAssistantResponse,
)
async def disable_assistant(
    assistant_id: UUID,
    body: AssistantDisableRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> GovernedAssistantResponse:
    """Disable / re-enable an assistant (admin only; #217, INV-8 enforcement).

    Disabling flips ``status`` to ``disabled`` (and stamps ``disabled_at``) so the
    existing run/chat/schedule gate refuses it — a disabled assistant cannot start.
    Re-enabling returns the head to ``draft`` (the owner re-publishes to run again).
    Admin-only (INV-5); tenant-scoped (INV-1); audited ``assistant.disabled``
    (INV-6). Cross-tenant/missing id → 404.
    """
    service = _build_governance_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    assistant = await service.set_disabled(assistant_id, disabled=body.disabled)
    await session.commit()
    return _to_governed_assistant(assistant)


@router.post(
    "/assistants/{assistant_id}/transfer-ownership",
    response_model=GovernedAssistantResponse,
)
async def transfer_assistant_ownership(
    assistant_id: UUID,
    body: AssistantOwnershipTransferRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> GovernedAssistantResponse:
    """Reassign an assistant's accountable owner to another tenant member (admin only; #217).

    The new owner must be a distinct member of the tenant (else 422, INV-8) — the
    admin rescue for an orphaned assistant. Admin-only (INV-5); tenant-scoped
    (INV-1); audited ``assistant.ownership_transferred`` (INV-6). Cross-tenant/
    missing id → 404.
    """
    service = _build_governance_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    assistant = await service.transfer_ownership(assistant_id, new_owner_id=body.newOwner)
    await session.commit()
    return _to_governed_assistant(assistant)


@router.post("/assistants/disable-orphans", response_model=BulkOrphanResponse)
async def disable_orphaned_assistants(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> BulkOrphanResponse:
    """Disable every orphaned assistant (owner deprovisioned) in the tenant (admin only; #217).

    E6-8 bulk control: an abandoned assistant should not keep running unattended.
    Admin-only (INV-5); tenant-scoped (INV-1); audits each ``assistant.disabled``
    (INV-6). Idempotent — an already-disabled orphan is skipped.
    """
    service = _build_governance_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    result = await service.bulk_disable_orphans()
    await session.commit()
    return _to_bulk_orphan(result)


class AutonomyPolicyResponse(BaseModel):
    """``#/components/schemas/AutonomyPolicy`` — the per-tenant assistant autonomy cap."""

    model_config = {"extra": "forbid"}

    max_autonomy: AutonomyLevel
    is_default: bool
    levels: list[AutonomyLevel]


class AutonomyPolicyUpdateRequest(BaseModel):
    """``#/components/schemas/AutonomyPolicyUpdate`` — set the per-tenant autonomy cap.

    ``max_autonomy`` is constrained to the ``AutonomyLevel`` enum at the wire (an
    unknown value → 422, INV-8), so no invalid ceiling can reach the service.
    """

    model_config = {"extra": "forbid"}

    max_autonomy: AutonomyLevel


def _to_autonomy_policy(view: AutonomyPolicyView) -> AutonomyPolicyResponse:
    return AutonomyPolicyResponse(
        max_autonomy=view.max_autonomy,
        is_default=view.is_default,
        levels=list(view.levels),
    )


@router.get("/autonomy-policy", response_model=AutonomyPolicyResponse)
async def get_autonomy_policy(
    session: DbSession,
    tenant_id: CurrentTenant,
) -> AutonomyPolicyResponse:
    """The caller's tenant's assistant autonomy cap (admin only; tenant-scoped; #218).

    ``max_autonomy`` is the ceiling an assistant's EFFECTIVE autonomy is min'd to;
    ``is_default`` is true when no cap is stored (no ceiling — an assistant runs at its
    own configured level). Admin-only via the router gate (INV-5); tenant-scoped via
    ``current_tenant`` (INV-1).
    """
    service = AutonomyPolicyService(session, tenant_id=tenant_id)
    return _to_autonomy_policy(await service.get_policy())


@router.patch("/autonomy-policy", response_model=AutonomyPolicyResponse)
async def update_autonomy_policy(
    body: AutonomyPolicyUpdateRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
) -> AutonomyPolicyResponse:
    """Set the per-tenant assistant autonomy cap (admin only; T1, audited; #218).

    A reversible, tenant-scoped **T1** governance write: admin-only via the router gate
    (INV-5); tenant-scoped via ``current_tenant`` (INV-1); the service audits
    ``autonomy_cap.updated`` (INV-6). The cap only ever NARROWS — it lowers an
    assistant's EFFECTIVE autonomy, never raises it. Publishing an assistant above the
    new ceiling is rejected (422), and a running assistant above it is clamped at the
    run-time tool gate. An unknown ``max_autonomy`` is **422** at the wire (INV-8).
    Returns the resulting cap.
    """
    service = AutonomyPolicyService(session, tenant_id=tenant_id)
    view = await service.set_policy(
        max_autonomy=body.max_autonomy,
        actor_id=principal.user_id,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    await session.commit()
    return _to_autonomy_policy(view)


class TenantBrandingResponse(BaseModel):
    """``#/components/schemas/TenantBranding`` — the tenant's application logo URL.

    ``logo_url`` is a short-TTL presigned GET URL for the tenant's uploaded logo,
    or ``null`` when none is set (the shell then renders the default brand mark).
    """

    model_config = {"extra": "forbid"}

    logo_url: str | None = None


@router.put("/branding", response_model=TenantBrandingResponse)
async def update_tenant_branding(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    object_store: ObjectStoreDep,
    file: Annotated[UploadFile, File()],
) -> TenantBrandingResponse:
    """Upload the tenant's application logo (admin only; T1, audited).

    An admin sets the per-tenant brand mark shown in the app shell for every user
    of the tenant. Stores the image (MinIO, #22) and persists its key on the tenant
    row; the shell reads the resulting presigned URL from ``GET /auth/me`` (and the
    admin panel from this 200). Admin-only via the router gate (INV-5); tenant-scoped
    via ``current_tenant`` (INV-1); the service audits the change (INV-6). Over-size →
    **413**, a non-image content-type → **415**, a missing/blank filename → **422**.
    """
    data = await file.read()
    # The declared content-type drives the allowlist check; default to the generic
    # octet-stream so a client that omits it is rejected by the allowlist (415)
    # rather than silently accepted.
    content_type = file.content_type or "application/octet-stream"
    filename = (file.filename or "").strip()
    if not filename:
        raise ValidationError("upload is missing a filename", code="missing_filename")

    service = AdminService(session, tenant_id=tenant_id, settings=settings)
    logo_url = await service.set_tenant_logo(
        object_store=object_store,
        logo_bytes=data,
        logo_content_type=content_type,
        logo_filename=filename,
        actor_id=principal.user_id,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    await session.commit()
    return TenantBrandingResponse(logo_url=logo_url)


@router.delete("/branding", status_code=status.HTTP_204_NO_CONTENT)
async def clear_tenant_branding(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
) -> Response:
    """Clear the tenant's application logo (admin only; T1, audited).

    Reverts the shell to the default brand mark for every user of the tenant. The
    reverse of ``PUT /branding``: sets the tenant's ``logo_key`` to null. Admin-only
    via the router gate (INV-5); tenant-scoped via ``current_tenant`` (INV-1); the
    service audits the change (INV-6). Idempotent — clearing an already-unset logo
    succeeds with **204**.
    """
    service = AdminService(session, tenant_id=tenant_id, settings=settings)
    await service.clear_tenant_logo(
        actor_id=principal.user_id,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class LlmProviderModelResponse(BaseModel):
    """``#/components/schemas/LlmProviderModel`` — one discovered model."""

    model_config = {"extra": "forbid"}

    id: str
    label: str | None = None


class ProviderValidationCheckResponse(BaseModel):
    """``#/components/schemas/ProviderValidationCheck`` — one independent check."""

    model_config = {"extra": "forbid"}

    name: str
    status: str
    code: str | None = None


class ProviderValidationResultResponse(BaseModel):
    """``#/components/schemas/ProviderValidationResult`` — one validation run."""

    model_config = {"extra": "forbid"}

    status: str
    checks: list[ProviderValidationCheckResponse]
    stage: str | None = None
    code: str | None = None
    retryable: bool
    correlation_id: str
    tested_model: str | None = None
    validated_at: datetime | None = None


class LlmProviderResponse(BaseModel):
    """``#/components/schemas/LlmProvider`` — the wire projection of a provider.

    Carries only ``has_api_key`` (presence) — **never** the stored API-key
    value or any fragment of it (spec 0029). The ``api_key_secret_ref`` and
    vault hint are server-internal and are not exposed.
    """

    model_config = {"extra": "forbid"}

    id: UUID
    name: str
    provider_type: str
    base_url: str
    enabled: bool
    status: str
    last_discovery_at: datetime | None = None
    last_error: str | None = None
    last_error_code: str | None = None
    discovered_models: list[LlmProviderModelResponse]
    has_api_key: bool
    validation_checks: list[ProviderValidationCheckResponse]
    validated_at: datetime | None = None
    validation_grandfathered: bool
    validation: ProviderValidationResultResponse | None = None
    owner_id: UUID
    created_at: datetime
    updated_at: datetime


class ProviderTestConnectionRequest(BaseModel):
    """``#/components/schemas/ProviderTestConnectionRequest`` — the model to test."""

    model_config = {"extra": "forbid"}

    model: str = Field(min_length=1, max_length=500)


class ProviderTestConnectionResponse(BaseModel):
    """``#/components/schemas/ProviderTestConnectionResponse``."""

    model_config = {"extra": "forbid"}

    provider: LlmProviderResponse
    validation: ProviderValidationResultResponse


class LlmProviderListResponse(BaseModel):
    """``#/components/schemas/LlmProviderList`` — the tenant's registered providers."""

    model_config = {"extra": "forbid"}

    items: list[LlmProviderResponse]


class LlmProviderCreateRequest(BaseModel):
    """``#/components/schemas/LlmProviderCreate`` — register a provider (write-only key).

    The optional ``api_key`` is write-only: stored envelope-encrypted via CC-C and
    never returned (the response carries only ``has_api_key`` presence).
    """

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=200)
    provider_type: str
    base_url: str
    api_key: str | None = Field(default=None, min_length=1)


class LlmProviderUpdateRequest(BaseModel):
    """``#/components/schemas/LlmProviderUpdate`` — any subset of fields; at least one.

    ``api_key`` is a tri-state on the wire: absent = leave the key unchanged, a
    string = rotate it, ``null`` = clear it. Pydantic collapses "absent" and "explicit
    null" to ``None``, so ``__pydantic_fields_set__`` distinguishes them (``api_key``
    in the set + ``None`` ⇒ clear).
    """

    model_config = {"extra": "forbid"}

    name: str | None = Field(default=None, min_length=1, max_length=200)
    base_url: str | None = None
    enabled: bool | None = None
    api_key: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _at_least_one(self) -> LlmProviderUpdateRequest:
        if not self.__pydantic_fields_set__:
            raise ValueError("at least one field must be provided")
        return self


def _to_validation_checks(
    checks: list[dict[str, object]],
) -> list[ProviderValidationCheckResponse]:
    return [
        ProviderValidationCheckResponse(
            name=str(c.get("name", "")),
            status=str(c.get("status", "unverified")),
            code=(str(c["code"]) if c.get("code") is not None else None),
        )
        for c in checks
    ]


def _to_llm_provider(provider: LlmProvider) -> LlmProviderResponse:
    return LlmProviderResponse(
        id=provider.id,
        name=provider.name,
        provider_type=provider.provider_type,
        base_url=provider.base_url,
        enabled=provider.enabled,
        status=provider.status.value,
        last_discovery_at=provider.last_discovery_at,
        last_error=provider.last_error,
        last_error_code=provider.last_error_code,
        discovered_models=[
            LlmProviderModelResponse(
                id=str(m.get("id", "")),
                label=(str(m["label"]) if m.get("label") is not None else None),
            )
            for m in provider.discovered_models
        ],
        has_api_key=provider.api_key_secret_ref is not None,
        validation_checks=_to_validation_checks(provider.validation_checks),
        validated_at=provider.validated_at,
        validation_grandfathered=provider.validation_grandfathered,
        validation=(
            ProviderValidationResultResponse.model_validate(provider.validation_result)
            if provider.validation_result is not None
            else None
        ),
        owner_id=provider.owner_id,
        created_at=provider.created_at,
        updated_at=provider.updated_at,
    )


def _build_llm_provider_service(
    *,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
    request: Request,
) -> LlmProviderService:
    """Assemble the per-request LLM-provider service (identity + settings + audit).

    Delegates to ``build_llm_provider_service`` (a ``services/`` factory), which owns
    the CC-C secrets service (the sole cipher importer — so no ``api/`` module ever
    touches plaintext). The router stays a thin (de)serialise + one-service call.
    """
    return build_llm_provider_service(
        session,
        settings=settings,
        tenant_id=tenant_id,
        owner_id=principal.user_id,
        roles=principal.roles,
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink,
            tenant_id=tenant_id,
            principal=principal,
            request=request,
        ),
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )


@router.get(
    "/llm-providers",
    response_model=LlmProviderListResponse,
    response_model_exclude_none=True,
)
async def list_llm_providers(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> LlmProviderListResponse:
    """The caller's tenant's registered LLM providers + discovered models + status.

    Admin-only via the router gate (INV-5); tenant-scoped via ``current_tenant``
    (INV-1). Reads expose only ``has_api_key`` presence, never the stored key or
    any fragment of it, alongside validation checks and the last validation result.
    """
    service = _build_llm_provider_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    providers = await service.list_providers()
    return LlmProviderListResponse(items=[_to_llm_provider(p) for p in providers])


@router.post(
    "/llm-providers",
    response_model=LlmProviderResponse,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def create_llm_provider(
    body: LlmProviderCreateRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> LlmProviderResponse:
    """Register an LLM provider, auto-discover its models, and return it (admin only).

    Validates the provider type + base URL (unsupported type / non-https / SSRF-blocked
    → 422). The optional ``api_key`` is stored envelope-encrypted via CC-C and never
    returned — the response carries only ``has_api_key`` presence. Successful discovery
    returns ``status: reachable`` with ``discovered_models``; authentication and chat
    capabilities remain unverified (authentication is not applicable without a key).
    Only an explicit Test connection can establish Ready. A failed discovery returns
    ``status: error`` with safe ``last_error`` / ``last_error_code`` diagnostics. Audited
    (INV-6). Admin-only via the router gate (INV-5); tenant-scoped (INV-1).
    """
    service = _build_llm_provider_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    provider = await service.create(
        name=body.name,
        provider_type=body.provider_type,
        base_url=body.base_url,
        api_key=body.api_key,
    )
    await session.commit()
    return _to_llm_provider(provider)


@router.patch(
    "/llm-providers/{provider_id}",
    response_model=LlmProviderResponse,
    response_model_exclude_none=True,
)
async def update_llm_provider(
    provider_id: UUID,
    body: LlmProviderUpdateRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> LlmProviderResponse:
    """Update a provider (rename, retarget, toggle, rotate/clear key); else 404 / 422.

    ``api_key`` is tri-state: absent = unchanged, a string = rotate, ``null`` = clear.
    Changing the ``base_url`` re-runs https + SSRF validation (else 422) and, like a
    key rotation or clearing, re-runs model discovery. Successful discovery resets the
    provider to ``status: reachable``; authentication and chat capabilities remain
    unverified (authentication is not applicable without a key) until Test connection
    establishes Ready. The key value is never returned — only ``has_api_key`` presence.
    Audited (INV-6). Admin-only (INV-5); tenant-scoped
    (INV-1) — a foreign-tenant id is 404 (never 403).
    """
    service = _build_llm_provider_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    clear_api_key = "api_key" in body.__pydantic_fields_set__ and body.api_key is None
    updated = await service.update(
        provider_id,
        name=body.name,
        base_url=body.base_url,
        enabled=body.enabled,
        api_key=body.api_key,
        clear_api_key=clear_api_key,
    )
    if updated is None:
        raise NotFoundError("LLM provider not found.")
    await session.commit()
    return _to_llm_provider(updated)


@router.delete("/llm-providers/{provider_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_llm_provider(
    provider_id: UUID,
    request: Request,
    response: Response,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> Response:
    """Delete a provider + its stored API key; else 404 (admin only; tenant-scoped)."""
    service = _build_llm_provider_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    deleted = await service.delete(provider_id)
    if not deleted:
        raise NotFoundError("LLM provider not found.")
    await session.commit()
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.post(
    "/llm-providers/{provider_id}/refresh",
    response_model=LlmProviderResponse,
    response_model_exclude_none=True,
)
async def refresh_llm_provider(
    provider_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> LlmProviderResponse:
    """Re-run model discovery for a provider on demand; persist the outcome. Else 404.

    Successful discovery returns ``status: reachable``; authentication and chat
    capabilities remain unverified (authentication is not applicable without a key).
    Only Test connection can establish Ready. Both discovery success and failure
    return **200** — the outcome is in ``status`` and the validation result, with safe
    ``last_error`` / ``last_error_code`` on failure. Reads expose only ``has_api_key``
    presence, never the key value or any fragment of it.
    Audited (INV-6). Admin-only (INV-5); tenant-scoped (INV-1).
    """
    service = _build_llm_provider_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    provider = await service.refresh(provider_id)
    if provider is None:
        raise NotFoundError("LLM provider not found.")
    await session.commit()
    return _to_llm_provider(provider)


@router.post(
    "/llm-providers/{provider_id}/test-connection",
    response_model=ProviderTestConnectionResponse,
    response_model_exclude_none=True,
)
async def test_llm_provider_connection(
    provider_id: UUID,
    body: ProviderTestConnectionRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> ProviderTestConnectionResponse:
    """Test a provider with ONE minimal bounded chat request; else 404 / 422.

    Sends a single ``max_tokens=1`` request to the admin-selected discovered
    model (the provider may bill for it). Success is the only path to
    ``status: ready``; failure records ``status: error`` with a stable safe
    code. Both outcomes return **200** with the validation result. An unknown
    model is **422**. Audited (INV-6). Admin-only (INV-5); tenant-scoped
    (INV-1) — a foreign-tenant id is 404.
    """
    service = _build_llm_provider_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        settings=settings,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    result = await service.test_connection(provider_id, model=body.model)
    if result is None:
        raise NotFoundError("LLM provider not found.")
    provider, outcome = result
    await session.commit()
    return ProviderTestConnectionResponse(
        provider=_to_llm_provider(provider),
        validation=ProviderValidationResultResponse(
            status=outcome.status.value,
            checks=_to_validation_checks(outcome.checks),
            stage=outcome.stage,
            code=outcome.code,
            retryable=outcome.retryable,
            correlation_id=extract_request_id(request) or "unknown",
            tested_model=outcome.tested_model,
            validated_at=outcome.validated_at,
        ),
    )
