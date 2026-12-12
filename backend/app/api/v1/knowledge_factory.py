"""Knowledge Factory REST API router (ADR-0046, #1099).

Thin validation & serialization layer over :class:`KnowledgeFactoryService`
(``backend/AGENTS.md``: ``api/ -> services/ -> domain/``). Auto-discovered under
``/api/v1`` by ``app.api.v1``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    SettingsDep,
    authenticated_denial_context,
    extract_request_id,
)
from app.domain.knowledge_factory import (
    AudienceScope,
    AuthorConsentRef,
    FlagCategory,
    FlagSeverity,
    FlagSource,
    FlagStatus,
    KnowledgeFlagEntity,
    KnowledgeProposalDecisionEntity,
    KnowledgeProposalEntity,
    KnowledgeVersionEntity,
    ProposalApprovalScope,
    ProposalDecisionKind,
    ProposalOperation,
    ProposalSource,
    ProposalStatus,
    ProposalTargetKind,
    ProvenanceRoot,
    ResourceRef,
    ResourceRefKind,
    SkillEnv,
    TenantSkillPointerEntity,
    TenantSkillVersionEntity,
)
from app.domain.tools import ApprovalMode
from app.services.knowledge_factory import (
    KnowledgeFactoryService,
    PolicyView,
    TenantSkillDetailResult,
)

router = APIRouter(tags=["knowledge-factory"])


# --- Request Schemas ---------------------------------------------------------


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResourceRefIn(_StrictModel):
    kind: ResourceRefKind
    id: str = Field(min_length=1, max_length=128)


class ProvenanceRootIn(_StrictModel):
    root_kind: ResourceRefKind
    root_id: str = Field(min_length=1, max_length=128)
    root_revision: str = Field(min_length=1, max_length=128)


class AuthorConsentRefIn(_StrictModel):
    consent_id: str = Field(min_length=1, max_length=128)
    generation: int = Field(ge=1)


class PolicyUpdateIn(_StrictModel):
    enabled: bool | None = None
    approval_posture: ApprovalMode | None = None
    target_overrides: dict[str, ApprovalMode] | None = None
    scope_overrides: dict[str, ApprovalMode] | None = None
    require_approval_for_rollback: bool | None = None
    disable_skill_on_root_revocation: bool | None = None
    k_anonymity_min_users: int | None = Field(default=None, ge=2, le=100)
    curator_max_proposals_per_run: int | None = Field(default=None, ge=1, le=100)


class FlagCreateIn(_StrictModel):
    category: FlagCategory
    severity: FlagSeverity = FlagSeverity.MEDIUM
    summary: str = Field(min_length=10, max_length=280)
    subject_key: str | None = Field(default=None, max_length=64)
    resource_refs: list[ResourceRefIn] = Field(default_factory=list, max_length=5)
    audience_scope: AudienceScope = AudienceScope.PERSONAL
    collection_scope_id: UUID | None = None
    space_scope_id: UUID | None = None
    session_id: UUID | None = None
    message_id: UUID | None = None
    run_id: UUID | None = None
    assistant_id: UUID | None = None


class FlagTriageIn(_StrictModel):
    status: FlagStatus
    assigned_to_user_id: UUID | None = None
    linked_proposal_id: UUID | None = None
    triage_note: str | None = Field(default=None, max_length=500)


class ProposalCreateIn(_StrictModel):
    target_kind: ProposalTargetKind
    target_id: str = Field(min_length=1, max_length=128)
    base_revision: int | None = Field(default=None, ge=1)
    operation: ProposalOperation
    audience_scope: AudienceScope
    scope_ref: str | None = Field(default=None, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(default="", max_length=1000)
    exact_diff: dict[str, Any]
    provenance_roots: list[ProvenanceRootIn] = Field(default_factory=list, max_length=64)
    author_consent_refs: list[AuthorConsentRefIn] = Field(default_factory=list)
    requires_human_resolution: bool = False
    conflict_markers: list[str] = Field(default_factory=list)
    flag_ids: list[UUID] = Field(default_factory=list, max_length=20)


class ProposalStageIn(_StrictModel):
    eval_passed: bool = True
    eval_summary: str | None = Field(default=None, max_length=500)


class ProposalDecisionIn(_StrictModel):
    decision: ProposalDecisionKind
    payload_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str | None = Field(default=None, max_length=500)


class ProposalPromoteIn(_StrictModel):
    payload_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class RollbackIn(_StrictModel):
    to_version: int | None = Field(default=None, ge=1)
    reason: str | None = Field(default=None, max_length=500)


class SkillRollbackIn(_StrictModel):
    to_version: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=500)


# --- Response Schemas --------------------------------------------------------


class ResourceRefOut(BaseModel):
    kind: ResourceRefKind
    id: str


class ProvenanceRootOut(BaseModel):
    root_kind: ResourceRefKind
    root_id: str
    root_revision: str
    revoked_at: datetime | None = None


class AuthorConsentRefOut(BaseModel):
    consent_id: str
    generation: int


class PolicyOut(BaseModel):
    id: UUID | None
    tenant_id: UUID
    enabled: bool
    approval_posture: ApprovalMode
    deployment_min_posture: ApprovalMode
    effective_posture: ApprovalMode
    target_overrides: dict[str, ApprovalMode]
    scope_overrides: dict[str, ApprovalMode]
    require_approval_for_rollback: bool
    disable_skill_on_root_revocation: bool
    k_anonymity_min_users: int
    curator_max_proposals_per_run: int
    updated_by: UUID | None = None
    updated_at: datetime


class FlagOut(BaseModel):
    id: UUID
    tenant_id: UUID
    category: FlagCategory
    severity: FlagSeverity
    summary: str
    subject_key: str | None = None
    resource_refs: list[ResourceRefOut]
    source: FlagSource
    audience_scope: AudienceScope
    collection_scope_id: UUID | None = None
    space_scope_id: UUID | None = None
    group_scope_id: UUID | None = None
    raised_by_user_id: UUID | None = None
    assigned_to_user_id: UUID | None = None
    session_id: UUID | None = None
    message_id: UUID | None = None
    run_id: UUID | None = None
    assistant_id: UUID | None = None
    status: FlagStatus
    linked_proposal_id: UUID | None = None
    triage_note: str | None = None
    created_at: datetime
    updated_at: datetime


class FlagListOut(BaseModel):
    items: list[FlagOut]
    total: int


class ProposalDecisionOut(BaseModel):
    id: UUID
    proposal_id: UUID
    decision: ProposalDecisionKind
    approval_scope: ProposalApprovalScope
    decider_id: UUID | None = None
    policy_id: UUID | None = None
    authorizing_admin_id: UUID | None = None
    payload_hash: str
    reason: str | None = None
    expires_at: datetime
    consumed_at: datetime | None = None
    created_at: datetime


class ProposalSummaryOut(BaseModel):
    id: UUID
    tenant_id: UUID
    target_kind: ProposalTargetKind
    target_id: str
    base_revision: int | None = None
    operation: ProposalOperation
    status: ProposalStatus
    audience_scope: AudienceScope
    scope_ref: str | None = None
    audience_revision: int
    title: str
    summary: str
    eval_gate_digest: str | None = None
    eval_passed: bool | None = None
    requires_human_resolution: bool
    source: ProposalSource
    payload_hash: str
    requester_id: UUID | None = None
    promoted_version_id: UUID | None = None
    promoted_revision: int | None = None
    invalidation_reason: str | None = None
    expires_at: datetime
    created_at: datetime
    updated_at: datetime


class ProposalDetailOut(ProposalSummaryOut):
    exact_diff: dict[str, Any]
    provenance_roots: list[ProvenanceRootOut]
    author_consent_refs: list[AuthorConsentRefOut]
    conflict_markers: list[str]
    decisions: list[ProposalDecisionOut]


class ProposalListOut(BaseModel):
    items: list[ProposalSummaryOut]
    total: int


class VersionOut(BaseModel):
    id: UUID
    tenant_id: UUID
    target_kind: ProposalTargetKind
    target_id: str
    version: int
    audience_scope: AudienceScope
    scope_ref: str | None = None
    payload: dict[str, Any]
    payload_hash: str
    provenance_roots: list[ProvenanceRootOut]
    proposal_id: UUID | None = None
    rolled_back_from_version: int | None = None
    is_active: bool
    stale_provenance: bool
    withheld: bool
    created_by: UUID | None = None
    created_at: datetime


class VersionListOut(BaseModel):
    items: list[VersionOut]


class PromoteOut(BaseModel):
    proposal: ProposalDetailOut
    version: VersionOut
    approval_scope: ProposalApprovalScope


class RollbackOut(BaseModel):
    target_kind: ProposalTargetKind
    target_id: str
    from_version: int
    to_version: int
    version: VersionOut


class TenantSkillPointerOut(BaseModel):
    skill_id: str
    env: SkillEnv
    version: int
    stale_provenance: bool
    disabled: bool
    proposal_id: UUID | None = None
    updated_by: UUID | None = None
    updated_at: datetime


class TenantSkillVersionOut(BaseModel):
    id: UUID
    tenant_id: UUID
    skill_id: str
    version: int
    audience_scope: AudienceScope
    scope_ref: str | None = None
    title: str
    family: str
    triggers: list[str]
    input: list[str]
    output: list[str]
    example: str
    required_tools: list[str]
    evidence: list[str]
    instructions: list[str]
    test_fixtures: list[dict[str, Any]]
    provenance_roots: list[ProvenanceRootOut]
    proposal_id: UUID | None = None
    created_by: UUID | None = None
    created_at: datetime


class TenantSkillDetailOut(BaseModel):
    skill_id: str
    pointers: list[TenantSkillPointerOut]
    versions: list[TenantSkillVersionOut]


class TenantSkillListOut(BaseModel):
    items: list[TenantSkillDetailOut]


class TenantSkillVersionListOut(BaseModel):
    items: list[TenantSkillVersionOut]


# --- Serializers -------------------------------------------------------------


def _policy_out(view: PolicyView) -> PolicyOut:
    p = view.policy
    return PolicyOut(
        id=p.id,
        tenant_id=p.tenant_id,
        enabled=p.enabled,
        approval_posture=p.approval_posture,
        deployment_min_posture=view.deployment_min_posture,
        effective_posture=view.effective_posture,
        target_overrides=dict(p.target_overrides),
        scope_overrides=dict(p.scope_overrides),
        require_approval_for_rollback=p.require_approval_for_rollback,
        disable_skill_on_root_revocation=p.disable_skill_on_root_revocation,
        k_anonymity_min_users=p.k_anonymity_min_users,
        curator_max_proposals_per_run=p.curator_max_proposals_per_run,
        updated_by=p.updated_by,
        updated_at=p.updated_at,
    )


def _flag_out(entity: KnowledgeFlagEntity) -> FlagOut:
    return FlagOut(
        id=entity.id,
        tenant_id=entity.tenant_id,
        category=entity.category,
        severity=entity.severity,
        summary=entity.summary,
        subject_key=entity.subject_key,
        resource_refs=[ResourceRefOut(kind=r.kind, id=r.id) for r in entity.resource_refs],
        source=entity.source,
        audience_scope=entity.audience_scope,
        collection_scope_id=entity.collection_scope_id,
        space_scope_id=entity.space_scope_id,
        group_scope_id=entity.group_scope_id,
        raised_by_user_id=entity.raised_by_user_id,
        assigned_to_user_id=entity.assigned_to_user_id,
        session_id=entity.session_id,
        message_id=entity.message_id,
        run_id=entity.run_id,
        assistant_id=entity.assistant_id,
        status=entity.status,
        linked_proposal_id=entity.linked_proposal_id,
        triage_note=entity.triage_note,
        created_at=entity.created_at,
        updated_at=entity.updated_at,
    )


def _decision_out(entity: KnowledgeProposalDecisionEntity) -> ProposalDecisionOut:
    return ProposalDecisionOut(
        id=entity.id,
        proposal_id=entity.proposal_id,
        decision=entity.decision,
        approval_scope=entity.approval_scope,
        decider_id=entity.decider_id,
        policy_id=entity.policy_id,
        authorizing_admin_id=entity.authorizing_admin_id,
        payload_hash=entity.payload_hash,
        reason=entity.reason,
        expires_at=entity.expires_at,
        consumed_at=entity.consumed_at,
        created_at=entity.created_at,
    )


def _proposal_summary_out(entity: KnowledgeProposalEntity) -> ProposalSummaryOut:
    return ProposalSummaryOut(
        id=entity.id,
        tenant_id=entity.tenant_id,
        target_kind=entity.target_kind,
        target_id=entity.target_id,
        base_revision=entity.base_revision,
        operation=entity.operation,
        status=entity.status,
        audience_scope=entity.audience_scope,
        scope_ref=entity.scope_ref,
        audience_revision=entity.audience_revision,
        title=entity.title,
        summary=entity.summary,
        eval_gate_digest=entity.eval_gate_digest,
        eval_passed=entity.eval_passed,
        requires_human_resolution=entity.requires_human_resolution,
        source=entity.source,
        payload_hash=entity.payload_hash,
        requester_id=entity.requester_id,
        promoted_version_id=entity.promoted_version_id,
        promoted_revision=entity.promoted_revision,
        invalidation_reason=entity.invalidation_reason,
        expires_at=entity.expires_at,
        created_at=entity.created_at,
        updated_at=entity.updated_at,
    )


def _proposal_detail_out(entity: KnowledgeProposalEntity) -> ProposalDetailOut:
    return ProposalDetailOut(
        **_proposal_summary_out(entity).model_dump(),
        exact_diff=dict(entity.exact_diff),
        provenance_roots=[
            ProvenanceRootOut(
                root_kind=r.root_kind,
                root_id=r.root_id,
                root_revision=r.root_revision,
                revoked_at=r.revoked_at,
            )
            for r in entity.provenance_roots
        ],
        author_consent_refs=[
            AuthorConsentRefOut(consent_id=c.consent_id, generation=c.generation)
            for c in entity.author_consent_refs
        ],
        conflict_markers=list(entity.conflict_markers),
        decisions=[_decision_out(d) for d in entity.decisions],
    )


def _version_out(entity: KnowledgeVersionEntity) -> VersionOut:
    return VersionOut(
        id=entity.id,
        tenant_id=entity.tenant_id,
        target_kind=entity.target_kind,
        target_id=entity.target_id,
        version=entity.version,
        audience_scope=entity.audience_scope,
        scope_ref=entity.scope_ref,
        payload=dict(entity.payload),
        payload_hash=entity.payload_hash,
        provenance_roots=[
            ProvenanceRootOut(
                root_kind=r.root_kind,
                root_id=r.root_id,
                root_revision=r.root_revision,
                revoked_at=r.revoked_at,
            )
            for r in entity.provenance_roots
        ],
        proposal_id=entity.proposal_id,
        rolled_back_from_version=entity.rolled_back_from_version,
        is_active=entity.is_active,
        stale_provenance=entity.stale_provenance,
        withheld=entity.withheld,
        created_by=entity.created_by,
        created_at=entity.created_at,
    )


def _skill_pointer_out(entity: TenantSkillPointerEntity) -> TenantSkillPointerOut:
    return TenantSkillPointerOut(
        skill_id=entity.skill_id,
        env=entity.env,
        version=entity.version,
        stale_provenance=entity.stale_provenance,
        disabled=entity.disabled,
        proposal_id=entity.proposal_id,
        updated_by=entity.updated_by,
        updated_at=entity.updated_at,
    )


def _skill_version_out(entity: TenantSkillVersionEntity) -> TenantSkillVersionOut:
    return TenantSkillVersionOut(
        id=entity.id,
        tenant_id=entity.tenant_id,
        skill_id=entity.skill_id,
        version=entity.version,
        audience_scope=entity.audience_scope,
        scope_ref=entity.scope_ref,
        title=entity.title,
        family=entity.family,
        triggers=list(entity.triggers),
        input=list(entity.input),
        output=list(entity.output),
        example=entity.example,
        required_tools=list(entity.required_tools),
        evidence=list(entity.evidence),
        instructions=list(entity.instructions),
        test_fixtures=[dict(f) for f in entity.test_fixtures],
        provenance_roots=[
            ProvenanceRootOut(
                root_kind=r.root_kind,
                root_id=r.root_id,
                root_revision=r.root_revision,
                revoked_at=r.revoked_at,
            )
            for r in entity.provenance_roots
        ],
        proposal_id=entity.proposal_id,
        created_by=entity.created_by,
        created_at=entity.created_at,
    )


def _skill_detail_out(detail: TenantSkillDetailResult) -> TenantSkillDetailOut:
    return TenantSkillDetailOut(
        skill_id=detail.skill_id,
        pointers=[_skill_pointer_out(p) for p in detail.pointers],
        versions=[_skill_version_out(v) for v in detail.versions],
    )


# --- Dependency Factory ------------------------------------------------------


async def _service(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    settings: SettingsDep,
) -> KnowledgeFactoryService:
    client_host = request.client.host if request.client is not None else None
    return KnowledgeFactoryService(
        session,
        tenant_id=tenant_id,
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
        ),
        request_id=extract_request_id(request) or "unknown",
        source_ip=client_host or "unknown",
        deployment_min_posture=settings.knowledge_min_approval_posture,
        proposal_ttl_seconds=settings.knowledge_proposal_ttl_seconds,
    )


Service = Annotated[KnowledgeFactoryService, Depends(_service)]


# --- Policy Endpoints --------------------------------------------------------


@router.get("/knowledge/policy", operation_id="getKnowledgeFactoryPolicy")
async def get_knowledge_factory_policy(
    principal: CurrentUser,
    service: Service,
) -> PolicyOut:
    return _policy_out(await service.get_policy(principal))


@router.patch("/knowledge/policy", operation_id="updateKnowledgeFactoryPolicy")
async def update_knowledge_factory_policy(
    body: PolicyUpdateIn,
    principal: CurrentUser,
    service: Service,
    session: DbSession,
) -> PolicyOut:
    result = await service.update_policy(
        principal,
        enabled=body.enabled,
        approval_posture=body.approval_posture,
        target_overrides=(
            {k: v.value for k, v in body.target_overrides.items()}
            if body.target_overrides is not None
            else None
        ),
        scope_overrides=(
            {k: v.value for k, v in body.scope_overrides.items()}
            if body.scope_overrides is not None
            else None
        ),
        require_approval_for_rollback=body.require_approval_for_rollback,
        disable_skill_on_root_revocation=body.disable_skill_on_root_revocation,
        k_anonymity_min_users=body.k_anonymity_min_users,
        curator_max_proposals_per_run=body.curator_max_proposals_per_run,
    )
    await session.commit()
    return _policy_out(result)


# --- Flag Endpoints ----------------------------------------------------------


@router.get("/knowledge/flags", operation_id="listKnowledgeFlags")
async def list_knowledge_flags(
    principal: CurrentUser,
    service: Service,
    status: FlagStatus | None = None,
    category: FlagCategory | None = None,
    audience_scope: AudienceScope | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> FlagListOut:
    items = await service.list_flags(
        principal,
        status=status,
        category=category,
        audience_scope=audience_scope,
        limit=limit,
        offset=offset,
    )
    return FlagListOut(items=[_flag_out(item) for item in items], total=len(items))


@router.post("/knowledge/flags", operation_id="createKnowledgeFlag", status_code=201)
async def create_knowledge_flag(
    body: FlagCreateIn,
    principal: CurrentUser,
    service: Service,
    session: DbSession,
) -> FlagOut:
    created = await service.create_flag(
        principal,
        category=body.category,
        severity=body.severity,
        summary=body.summary,
        subject_key=body.subject_key,
        resource_refs=[ResourceRef(kind=r.kind, id=r.id) for r in body.resource_refs],
        source=FlagSource.MANUAL,
        audience_scope=body.audience_scope,
        collection_scope_id=body.collection_scope_id,
        space_scope_id=body.space_scope_id,
        session_id=body.session_id,
        message_id=body.message_id,
        run_id=body.run_id,
        assistant_id=body.assistant_id,
    )
    await session.commit()
    return _flag_out(created)


@router.get("/knowledge/flags/{flag_id}", operation_id="getKnowledgeFlag")
async def get_knowledge_flag(
    flag_id: UUID,
    principal: CurrentUser,
    service: Service,
) -> FlagOut:
    return _flag_out(await service.get_flag(principal, flag_id))


@router.patch("/knowledge/flags/{flag_id}", operation_id="triageKnowledgeFlag")
async def triage_knowledge_flag(
    flag_id: UUID,
    body: FlagTriageIn,
    principal: CurrentUser,
    service: Service,
    session: DbSession,
) -> FlagOut:
    updated = await service.triage_flag(
        principal,
        flag_id,
        status=body.status,
        assigned_to_user_id=body.assigned_to_user_id,
        linked_proposal_id=body.linked_proposal_id,
        triage_note=body.triage_note,
        update_assignee="assigned_to_user_id" in body.model_fields_set,
        update_proposal="linked_proposal_id" in body.model_fields_set,
        update_note="triage_note" in body.model_fields_set,
    )
    await session.commit()
    return _flag_out(updated)


# --- Proposal Endpoints ------------------------------------------------------


@router.get("/knowledge/proposals", operation_id="listKnowledgeProposals")
async def list_knowledge_proposals(
    principal: CurrentUser,
    service: Service,
    status: ProposalStatus | None = None,
    target_kind: ProposalTargetKind | None = None,
    audience_scope: AudienceScope | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ProposalListOut:
    items = await service.list_proposals(
        principal,
        status=status,
        target_kind=target_kind,
        audience_scope=audience_scope,
        limit=limit,
        offset=offset,
    )
    return ProposalListOut(
        items=[_proposal_summary_out(item) for item in items],
        total=len(items),
    )


@router.post("/knowledge/proposals", operation_id="createKnowledgeProposal", status_code=201)
async def create_knowledge_proposal(
    body: ProposalCreateIn,
    principal: CurrentUser,
    service: Service,
    session: DbSession,
) -> ProposalDetailOut:
    created = await service.create_proposal(
        principal,
        target_kind=body.target_kind,
        target_id=body.target_id,
        base_revision=body.base_revision,
        operation=body.operation,
        audience_scope=body.audience_scope,
        scope_ref=body.scope_ref,
        title=body.title,
        summary=body.summary,
        exact_diff=body.exact_diff,
        provenance_roots=[
            ProvenanceRoot(
                root_kind=r.root_kind,
                root_id=r.root_id,
                root_revision=r.root_revision,
            )
            for r in body.provenance_roots
        ],
        author_consent_refs=[
            AuthorConsentRef(consent_id=c.consent_id, generation=c.generation)
            for c in body.author_consent_refs
        ],
        requires_human_resolution=body.requires_human_resolution,
        conflict_markers=body.conflict_markers,
        source=ProposalSource.MANUAL,
        flag_ids=body.flag_ids,
    )
    await session.commit()
    return _proposal_detail_out(created)


@router.get("/knowledge/proposals/{proposal_id}", operation_id="getKnowledgeProposal")
async def get_knowledge_proposal(
    proposal_id: UUID,
    principal: CurrentUser,
    service: Service,
) -> ProposalDetailOut:
    return _proposal_detail_out(await service.get_proposal(principal, proposal_id))


@router.post("/knowledge/proposals/{proposal_id}/stage", operation_id="stageKnowledgeProposal")
async def stage_knowledge_proposal(
    proposal_id: UUID,
    principal: CurrentUser,
    service: Service,
    session: DbSession,
    body: ProposalStageIn | None = None,
) -> ProposalDetailOut:
    payload = body or ProposalStageIn()
    staged = await service.stage_proposal(
        principal,
        proposal_id,
        eval_passed=payload.eval_passed,
        eval_summary=payload.eval_summary,
    )
    await session.commit()
    return _proposal_detail_out(staged)


@router.post("/knowledge/proposals/{proposal_id}/submit", operation_id="submitKnowledgeProposal")
async def submit_knowledge_proposal(
    proposal_id: UUID,
    principal: CurrentUser,
    service: Service,
    session: DbSession,
) -> ProposalDetailOut:
    submitted = await service.submit_proposal(principal, proposal_id)
    await session.commit()
    return _proposal_detail_out(submitted)


@router.post(
    "/knowledge/proposals/{proposal_id}/decisions",
    operation_id="decideKnowledgeProposal",
)
async def decide_knowledge_proposal(
    proposal_id: UUID,
    body: ProposalDecisionIn,
    principal: CurrentUser,
    service: Service,
    session: DbSession,
) -> ProposalDetailOut:
    decided = await service.decide_proposal(
        principal,
        proposal_id,
        decision=body.decision,
        payload_hash=body.payload_hash,
        reason=body.reason,
    )
    await session.commit()
    return _proposal_detail_out(decided)


@router.post(
    "/knowledge/proposals/{proposal_id}/promote",
    operation_id="promoteKnowledgeProposal",
)
async def promote_knowledge_proposal(
    proposal_id: UUID,
    principal: CurrentUser,
    service: Service,
    session: DbSession,
    body: ProposalPromoteIn | None = None,
) -> PromoteOut:
    payload = body or ProposalPromoteIn()
    result = await service.promote_proposal(
        principal,
        proposal_id,
        payload_hash=payload.payload_hash,
    )
    await session.commit()
    return PromoteOut(
        proposal=_proposal_detail_out(result.proposal),
        version=_version_out(result.version),
        approval_scope=result.approval_scope,
    )


@router.post(
    "/knowledge/proposals/{proposal_id}/rollback",
    operation_id="rollbackKnowledgeProposal",
)
async def rollback_knowledge_proposal(
    proposal_id: UUID,
    principal: CurrentUser,
    service: Service,
    session: DbSession,
    body: RollbackIn | None = None,
) -> RollbackOut:
    payload = body or RollbackIn()
    result = await service.rollback_proposal(
        principal,
        proposal_id,
        to_version=payload.to_version,
        reason=payload.reason,
    )
    await session.commit()
    return RollbackOut(
        target_kind=result.target_kind,
        target_id=result.target_id,
        from_version=result.from_version,
        to_version=result.to_version,
        version=_version_out(result.version),
    )


# --- Versions & Tenant Skills Endpoints --------------------------------------


@router.get("/knowledge/versions", operation_id="listKnowledgeVersions")
async def list_knowledge_versions(
    principal: CurrentUser,
    service: Service,
    target_kind: ProposalTargetKind | None = None,
    target_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> VersionListOut:
    items = await service.list_versions(
        principal,
        target_kind=target_kind,
        target_id=target_id,
        limit=limit,
    )
    return VersionListOut(items=[_version_out(item) for item in items])


@router.get("/skills", operation_id="listTenantSkills")
async def list_tenant_skills(
    principal: CurrentUser,
    service: Service,
) -> TenantSkillListOut:
    items = await service.list_tenant_skills(principal)
    return TenantSkillListOut(items=[_skill_detail_out(item) for item in items])


@router.get("/skills/{skill_id}", operation_id="getTenantSkill")
async def get_tenant_skill(
    skill_id: str,
    principal: CurrentUser,
    service: Service,
) -> TenantSkillDetailOut:
    return _skill_detail_out(await service.get_tenant_skill(principal, skill_id))


@router.get("/skills/{skill_id}/versions", operation_id="listTenantSkillVersions")
async def list_tenant_skill_versions(
    skill_id: str,
    principal: CurrentUser,
    service: Service,
) -> TenantSkillVersionListOut:
    items = await service.list_tenant_skill_versions(principal, skill_id)
    return TenantSkillVersionListOut(items=[_skill_version_out(item) for item in items])


@router.post("/skills/{skill_id}/rollback", operation_id="rollbackTenantSkill")
async def rollback_tenant_skill(
    skill_id: str,
    body: SkillRollbackIn,
    principal: CurrentUser,
    service: Service,
    session: DbSession,
) -> RollbackOut:
    result = await service.rollback_tenant_skill(
        principal,
        skill_id,
        to_version=body.to_version,
        reason=body.reason,
    )
    await session.commit()
    return RollbackOut(
        target_kind=result.target_kind,
        target_id=result.target_id,
        from_version=result.from_version,
        to_version=result.to_version,
        version=_version_out(result.version),
    )
