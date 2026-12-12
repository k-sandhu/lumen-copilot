"""Tenant-scoped SQLAlchemy 2.0 repositories for Knowledge Factory (ADR-0046, #1099).

Every query carries an explicit ``tenant_id == self._tenant_id`` predicate (INV-1)
backed by fail-closed PostgreSQL Row-Level Security (migration ``0073_knowledge_factory``).
Repositories map ORM rows <-> pure domain entities so ``AsyncSession`` and ORM
objects never escape ``app.db``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    KnowledgeFactoryPolicy,
    KnowledgeFlag,
    KnowledgeProposal,
    KnowledgeProposalDecision,
    KnowledgeProposalProvenance,
    KnowledgeVersion,
    TenantSkillPointer,
    TenantSkillVersion,
)
from app.domain.knowledge_factory import (
    OPEN_PROPOSAL_STATUSES,
    AudienceScope,
    AuthorConsentRef,
    FlagCategory,
    FlagSeverity,
    FlagSource,
    FlagStatus,
    KnowledgeFactoryPolicyEntity,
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


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _opt_utc(value: datetime | None) -> datetime | None:
    return _utc(value) if value is not None else None


def _to_policy(row: KnowledgeFactoryPolicy) -> KnowledgeFactoryPolicyEntity:
    return KnowledgeFactoryPolicyEntity(
        id=row.id,
        tenant_id=row.tenant_id,
        enabled=row.enabled,
        approval_posture=ApprovalMode(row.approval_posture),
        target_overrides={k: ApprovalMode(v) for k, v in (row.target_overrides or {}).items()},
        scope_overrides={k: ApprovalMode(v) for k, v in (row.scope_overrides or {}).items()},
        require_approval_for_rollback=row.require_approval_for_rollback,
        disable_skill_on_root_revocation=row.disable_skill_on_root_revocation,
        k_anonymity_min_users=row.k_anonymity_min_users,
        curator_max_proposals_per_run=row.curator_max_proposals_per_run,
        updated_by=row.updated_by,
        updated_at=_utc(row.updated_at),
    )


def _to_flag(row: KnowledgeFlag) -> KnowledgeFlagEntity:
    refs = tuple(
        ResourceRef(kind=ResourceRefKind(item["kind"]), id=item["id"])
        for item in (row.resource_refs or [])
    )
    return KnowledgeFlagEntity(
        id=row.id,
        tenant_id=row.tenant_id,
        category=FlagCategory(row.category),
        severity=FlagSeverity(row.severity),
        summary=row.summary,
        subject_key=row.subject_key,
        resource_refs=refs,
        source=FlagSource(row.source),
        audience_scope=AudienceScope(row.audience_scope),
        collection_scope_id=row.collection_scope_id,
        space_scope_id=row.space_scope_id,
        group_scope_id=row.group_scope_id,
        raised_by_user_id=row.raised_by_user_id,
        assigned_to_user_id=row.assigned_to_user_id,
        session_id=row.session_id,
        message_id=row.message_id,
        run_id=row.run_id,
        assistant_id=row.assistant_id,
        status=FlagStatus(row.status),
        linked_proposal_id=row.linked_proposal_id,
        triage_note=row.triage_note,
        created_at=_utc(row.created_at),
        updated_at=_utc(row.updated_at),
    )


def _to_provenance(row: KnowledgeProposalProvenance) -> ProvenanceRoot:
    return ProvenanceRoot(
        root_kind=ResourceRefKind(row.root_kind),
        root_id=row.root_id,
        root_revision=row.root_revision,
        revoked_at=_opt_utc(row.revoked_at),
    )


def _to_decision(row: KnowledgeProposalDecision) -> KnowledgeProposalDecisionEntity:
    return KnowledgeProposalDecisionEntity(
        id=row.id,
        tenant_id=row.tenant_id,
        proposal_id=row.proposal_id,
        decision=ProposalDecisionKind(row.decision),
        approval_scope=ProposalApprovalScope(row.approval_scope),
        decider_id=row.decider_id,
        policy_id=row.policy_id,
        authorizing_admin_id=row.authorizing_admin_id,
        payload_hash=row.payload_hash,
        reason=row.reason,
        expires_at=_utc(row.expires_at),
        consumed_at=_opt_utc(row.consumed_at),
        created_at=_utc(row.created_at),
    )


def _to_proposal(
    row: KnowledgeProposal,
    *,
    provenance: Sequence[KnowledgeProposalProvenance] = (),
    decisions: Sequence[KnowledgeProposalDecision] = (),
) -> KnowledgeProposalEntity:
    consents = tuple(
        AuthorConsentRef(
            consent_id=str(item["consent_id"]),
            generation=int(item["generation"]),  # type: ignore[call-overload]
        )
        for item in (row.author_consent_refs or [])
    )
    return KnowledgeProposalEntity(
        id=row.id,
        tenant_id=row.tenant_id,
        target_kind=ProposalTargetKind(row.target_kind),
        target_id=row.target_id,
        base_revision=row.base_revision,
        operation=ProposalOperation(row.operation),
        status=ProposalStatus(row.status),
        audience_scope=AudienceScope(row.audience_scope),
        scope_ref=row.scope_ref,
        audience_revision=row.audience_revision,
        title=row.title,
        summary=row.summary,
        exact_diff=dict(row.exact_diff or {}),
        author_consent_refs=consents,
        eval_gate_digest=row.eval_gate_digest,
        eval_passed=row.eval_passed,
        requires_human_resolution=row.requires_human_resolution,
        conflict_markers=tuple(row.conflict_markers or ()),
        source=ProposalSource(row.source),
        dedup_key=row.dedup_key,
        nonce=row.nonce,
        payload_hash=row.payload_hash,
        requester_id=row.requester_id,
        promoted_version_id=row.promoted_version_id,
        promoted_revision=row.promoted_revision,
        invalidation_reason=row.invalidation_reason,
        expires_at=_utc(row.expires_at),
        created_at=_utc(row.created_at),
        updated_at=_utc(row.updated_at),
        provenance_roots=tuple(_to_provenance(p) for p in provenance),
        decisions=tuple(_to_decision(d) for d in decisions),
    )


def _deserialize_roots(raw: Sequence[Mapping[str, Any]] | None) -> tuple[ProvenanceRoot, ...]:
    roots: list[ProvenanceRoot] = []
    for item in raw or ():
        revoked_raw = item.get("revoked_at")
        revoked_at = (
            datetime.fromisoformat(revoked_raw)
            if isinstance(revoked_raw, str) and revoked_raw
            else None
        )
        roots.append(
            ProvenanceRoot(
                root_kind=ResourceRefKind(str(item["root_kind"])),
                root_id=str(item["root_id"]),
                root_revision=str(item["root_revision"]),
                revoked_at=revoked_at,
            )
        )
    return tuple(roots)


def _to_version(row: KnowledgeVersion) -> KnowledgeVersionEntity:
    return KnowledgeVersionEntity(
        id=row.id,
        tenant_id=row.tenant_id,
        target_kind=ProposalTargetKind(row.target_kind),
        target_id=row.target_id,
        version=row.version,
        audience_scope=AudienceScope(row.audience_scope),
        scope_ref=row.scope_ref,
        payload=dict(row.payload or {}),
        payload_hash=row.payload_hash,
        provenance_roots=_deserialize_roots(row.provenance_roots),
        proposal_id=row.proposal_id,
        rolled_back_from_version=row.rolled_back_from_version,
        is_active=row.is_active,
        stale_provenance=row.stale_provenance,
        withheld=row.withheld,
        created_by=row.created_by,
        created_at=_utc(row.created_at),
    )


def _to_skill_version(row: TenantSkillVersion) -> TenantSkillVersionEntity:
    return TenantSkillVersionEntity(
        id=row.id,
        tenant_id=row.tenant_id,
        skill_id=row.skill_id,
        version=row.version,
        audience_scope=AudienceScope(row.audience_scope),
        scope_ref=row.scope_ref,
        title=row.title,
        family=row.family,
        triggers=tuple(row.triggers or ()),
        input=tuple(row.input or ()),
        output=tuple(row.output or ()),
        example=row.example,
        required_tools=tuple(row.required_tools or ()),
        evidence=tuple(row.evidence or ()),
        instructions=tuple(row.instructions or ()),
        test_fixtures=tuple(dict(f) for f in (row.test_fixtures or ())),
        provenance_roots=_deserialize_roots(row.provenance_roots),
        proposal_id=row.proposal_id,
        created_by=row.created_by,
        created_at=_utc(row.created_at),
    )


def _to_skill_pointer(row: TenantSkillPointer) -> TenantSkillPointerEntity:
    return TenantSkillPointerEntity(
        id=row.id,
        tenant_id=row.tenant_id,
        skill_id=row.skill_id,
        env=SkillEnv(row.env),
        version=row.version,
        stale_provenance=row.stale_provenance,
        disabled=row.disabled,
        proposal_id=row.proposal_id,
        updated_by=row.updated_by,
        updated_at=_utc(row.updated_at),
    )


class KnowledgeFactoryRepository:
    """Tenant-scoped persistence for all Knowledge Factory tables (INV-1)."""

    def __init__(self, session: AsyncSession, tenant_id: UUID) -> None:
        self._session = session
        self._tenant_id = tenant_id

    # --- Policy --------------------------------------------------------------

    async def get_policy(self) -> KnowledgeFactoryPolicyEntity | None:
        stmt = select(KnowledgeFactoryPolicy).where(
            KnowledgeFactoryPolicy.tenant_id == self._tenant_id
        )
        row = await self._session.scalar(stmt)
        return _to_policy(row) if row is not None else None

    async def upsert_policy(
        self,
        *,
        enabled: bool,
        approval_posture: ApprovalMode,
        target_overrides: Mapping[str, ApprovalMode],
        scope_overrides: Mapping[str, ApprovalMode],
        require_approval_for_rollback: bool,
        disable_skill_on_root_revocation: bool,
        k_anonymity_min_users: int,
        curator_max_proposals_per_run: int,
        updated_by: UUID,
    ) -> KnowledgeFactoryPolicyEntity:
        stmt = select(KnowledgeFactoryPolicy).where(
            KnowledgeFactoryPolicy.tenant_id == self._tenant_id
        )
        row = await self._session.scalar(stmt)
        now = datetime.now(UTC)
        serialized_targets = {k: v.value for k, v in target_overrides.items()}
        serialized_scopes = {k: v.value for k, v in scope_overrides.items()}
        if row is None:
            row = KnowledgeFactoryPolicy(
                tenant_id=self._tenant_id,
                enabled=enabled,
                approval_posture=approval_posture.value,
                target_overrides=serialized_targets,
                scope_overrides=serialized_scopes,
                require_approval_for_rollback=require_approval_for_rollback,
                disable_skill_on_root_revocation=disable_skill_on_root_revocation,
                k_anonymity_min_users=k_anonymity_min_users,
                curator_max_proposals_per_run=curator_max_proposals_per_run,
                updated_by=updated_by,
                created_at=now,
                updated_at=now,
            )
            self._session.add(row)
        else:
            row.enabled = enabled
            row.approval_posture = approval_posture.value
            row.target_overrides = serialized_targets
            row.scope_overrides = serialized_scopes
            row.require_approval_for_rollback = require_approval_for_rollback
            row.disable_skill_on_root_revocation = disable_skill_on_root_revocation
            row.k_anonymity_min_users = k_anonymity_min_users
            row.curator_max_proposals_per_run = curator_max_proposals_per_run
            row.updated_by = updated_by
            row.updated_at = now
        await self._session.flush()
        return _to_policy(row)

    # --- Flags ---------------------------------------------------------------

    async def create_flag(
        self,
        *,
        category: FlagCategory,
        severity: FlagSeverity,
        summary: str,
        subject_key: str | None,
        resource_refs: Sequence[ResourceRef],
        source: FlagSource,
        audience_scope: AudienceScope,
        collection_scope_id: UUID | None,
        space_scope_id: UUID | None,
        group_scope_id: UUID | None,
        raised_by_user_id: UUID | None,
        session_id: UUID | None,
        message_id: UUID | None,
        run_id: UUID | None,
        assistant_id: UUID | None,
    ) -> KnowledgeFlagEntity:
        now = datetime.now(UTC)
        row = KnowledgeFlag(
            tenant_id=self._tenant_id,
            category=category.value,
            severity=severity.value,
            summary=summary,
            subject_key=subject_key,
            resource_refs=[r.to_dict() for r in resource_refs],
            source=source.value,
            audience_scope=audience_scope.value,
            collection_scope_id=collection_scope_id,
            space_scope_id=space_scope_id,
            group_scope_id=group_scope_id,
            raised_by_user_id=raised_by_user_id,
            session_id=session_id,
            message_id=message_id,
            run_id=run_id,
            assistant_id=assistant_id,
            status=FlagStatus.OPEN.value,
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        await self._session.flush()
        return _to_flag(row)

    async def get_flag(self, flag_id: UUID) -> KnowledgeFlagEntity | None:
        stmt = select(KnowledgeFlag).where(
            KnowledgeFlag.tenant_id == self._tenant_id,
            KnowledgeFlag.id == flag_id,
        )
        row = await self._session.scalar(stmt)
        return _to_flag(row) if row is not None else None

    async def list_flags(
        self,
        *,
        status: FlagStatus | None = None,
        category: FlagCategory | None = None,
        audience_scope: AudienceScope | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[KnowledgeFlagEntity]:
        stmt = select(KnowledgeFlag).where(KnowledgeFlag.tenant_id == self._tenant_id)
        if status is not None:
            stmt = stmt.where(KnowledgeFlag.status == status.value)
        if category is not None:
            stmt = stmt.where(KnowledgeFlag.category == category.value)
        if audience_scope is not None:
            stmt = stmt.where(KnowledgeFlag.audience_scope == audience_scope.value)
        stmt = stmt.order_by(KnowledgeFlag.created_at.desc()).offset(offset).limit(limit)
        rows = await self._session.scalars(stmt)
        return [_to_flag(r) for r in rows]

    async def update_flag_triage(
        self,
        flag_id: UUID,
        *,
        status: FlagStatus,
        assigned_to_user_id: UUID | None,
        linked_proposal_id: UUID | None,
        triage_note: str | None,
        update_assignee: bool = False,
        update_proposal: bool = False,
        update_note: bool = False,
    ) -> KnowledgeFlagEntity | None:
        stmt = select(KnowledgeFlag).where(
            KnowledgeFlag.tenant_id == self._tenant_id,
            KnowledgeFlag.id == flag_id,
        )
        row = await self._session.scalar(stmt)
        if row is None:
            return None
        row.status = status.value
        if update_assignee:
            row.assigned_to_user_id = assigned_to_user_id
        if update_proposal:
            row.linked_proposal_id = linked_proposal_id
        if update_note:
            row.triage_note = triage_note
        row.updated_at = datetime.now(UTC)
        await self._session.flush()
        return _to_flag(row)

    # --- Proposals -----------------------------------------------------------

    async def create_proposal(
        self,
        *,
        proposal_id: UUID,
        target_kind: ProposalTargetKind,
        target_id: str,
        base_revision: int | None,
        operation: ProposalOperation,
        audience_scope: AudienceScope,
        scope_ref: str | None,
        audience_revision: int,
        title: str,
        summary: str,
        exact_diff: Mapping[str, Any],
        author_consent_refs: Sequence[AuthorConsentRef],
        requires_human_resolution: bool,
        conflict_markers: Sequence[str],
        source: ProposalSource,
        dedup_key: str,
        nonce: str,
        payload_hash: str,
        requester_id: UUID | None,
        expires_at: datetime,
        provenance_roots: Sequence[ProvenanceRoot],
    ) -> KnowledgeProposalEntity:
        now = datetime.now(UTC)
        row = KnowledgeProposal(
            id=proposal_id,
            tenant_id=self._tenant_id,
            target_kind=target_kind.value,
            target_id=target_id,
            base_revision=base_revision,
            operation=operation.value,
            status=ProposalStatus.DRAFT.value,
            audience_scope=audience_scope.value,
            scope_ref=scope_ref,
            audience_revision=audience_revision,
            title=title,
            summary=summary,
            exact_diff=dict(exact_diff),
            author_consent_refs=[c.to_dict() for c in author_consent_refs],
            requires_human_resolution=requires_human_resolution,
            conflict_markers=list(conflict_markers),
            source=source.value,
            dedup_key=dedup_key,
            nonce=nonce,
            payload_hash=payload_hash,
            requester_id=requester_id,
            expires_at=expires_at,
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        await self._session.flush()

        prov_rows: list[KnowledgeProposalProvenance] = []
        for root in provenance_roots:
            prov_row = KnowledgeProposalProvenance(
                tenant_id=self._tenant_id,
                proposal_id=row.id,
                root_kind=root.root_kind.value,
                root_id=root.root_id,
                root_revision=root.root_revision,
                revoked_at=root.revoked_at,
                created_at=now,
            )
            self._session.add(prov_row)
            prov_rows.append(prov_row)
        await self._session.flush()
        return _to_proposal(row, provenance=prov_rows, decisions=())

    async def _load_provenance(self, proposal_id: UUID) -> list[KnowledgeProposalProvenance]:
        stmt = (
            select(KnowledgeProposalProvenance)
            .where(
                KnowledgeProposalProvenance.tenant_id == self._tenant_id,
                KnowledgeProposalProvenance.proposal_id == proposal_id,
            )
            .order_by(
                KnowledgeProposalProvenance.root_kind.asc(),
                KnowledgeProposalProvenance.root_id.asc(),
            )
        )
        return list(await self._session.scalars(stmt))

    async def _load_decisions(self, proposal_id: UUID) -> list[KnowledgeProposalDecision]:
        stmt = (
            select(KnowledgeProposalDecision)
            .where(
                KnowledgeProposalDecision.tenant_id == self._tenant_id,
                KnowledgeProposalDecision.proposal_id == proposal_id,
            )
            .order_by(KnowledgeProposalDecision.created_at.asc())
        )
        return list(await self._session.scalars(stmt))

    async def get_proposal(
        self, proposal_id: UUID, *, for_update: bool = False
    ) -> KnowledgeProposalEntity | None:
        stmt = select(KnowledgeProposal).where(
            KnowledgeProposal.tenant_id == self._tenant_id,
            KnowledgeProposal.id == proposal_id,
        )
        if for_update:
            stmt = stmt.with_for_update()
        row = await self._session.scalar(stmt)
        if row is None:
            return None
        prov = await self._load_provenance(row.id)
        decisions = await self._load_decisions(row.id)
        return _to_proposal(row, provenance=prov, decisions=decisions)

    async def list_proposals(
        self,
        *,
        status: ProposalStatus | None = None,
        target_kind: ProposalTargetKind | None = None,
        audience_scope: AudienceScope | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[KnowledgeProposalEntity]:
        stmt = select(KnowledgeProposal).where(KnowledgeProposal.tenant_id == self._tenant_id)
        if status is not None:
            stmt = stmt.where(KnowledgeProposal.status == status.value)
        if target_kind is not None:
            stmt = stmt.where(KnowledgeProposal.target_kind == target_kind.value)
        if audience_scope is not None:
            stmt = stmt.where(KnowledgeProposal.audience_scope == audience_scope.value)
        stmt = stmt.order_by(KnowledgeProposal.created_at.desc()).offset(offset).limit(limit)
        rows = list(await self._session.scalars(stmt))
        return [_to_proposal(r) for r in rows]

    async def update_proposal_staging(
        self,
        proposal_id: UUID,
        *,
        eval_gate_digest: str,
        eval_passed: bool,
        payload_hash: str,
        status: ProposalStatus,
    ) -> KnowledgeProposalEntity | None:
        stmt = select(KnowledgeProposal).where(
            KnowledgeProposal.tenant_id == self._tenant_id,
            KnowledgeProposal.id == proposal_id,
        )
        row = await self._session.scalar(stmt)
        if row is None:
            return None
        row.eval_gate_digest = eval_gate_digest
        row.eval_passed = eval_passed
        row.payload_hash = payload_hash
        row.status = status.value
        row.updated_at = datetime.now(UTC)
        await self._session.flush()
        return _to_proposal(
            row,
            provenance=await self._load_provenance(row.id),
            decisions=await self._load_decisions(row.id),
        )

    async def update_proposal_status(
        self,
        proposal_id: UUID,
        *,
        status: ProposalStatus,
        invalidation_reason: str | None = None,
        promoted_version_id: UUID | None = None,
        promoted_revision: int | None = None,
    ) -> KnowledgeProposalEntity | None:
        stmt = select(KnowledgeProposal).where(
            KnowledgeProposal.tenant_id == self._tenant_id,
            KnowledgeProposal.id == proposal_id,
        )
        row = await self._session.scalar(stmt)
        if row is None:
            return None
        row.status = status.value
        if invalidation_reason is not None:
            row.invalidation_reason = invalidation_reason
        if promoted_version_id is not None:
            row.promoted_version_id = promoted_version_id
        if promoted_revision is not None:
            row.promoted_revision = promoted_revision
        row.updated_at = datetime.now(UTC)
        await self._session.flush()
        return _to_proposal(
            row,
            provenance=await self._load_provenance(row.id),
            decisions=await self._load_decisions(row.id),
        )

    async def supersede_prior_promoted_proposals(
        self,
        *,
        target_kind: ProposalTargetKind,
        target_id: str,
        exclude_proposal_id: UUID,
    ) -> int:
        stmt = (
            update(KnowledgeProposal)
            .where(
                KnowledgeProposal.tenant_id == self._tenant_id,
                KnowledgeProposal.target_kind == target_kind.value,
                KnowledgeProposal.target_id == target_id,
                KnowledgeProposal.status == ProposalStatus.PROMOTED.value,
                KnowledgeProposal.id != exclude_proposal_id,
            )
            .values(status=ProposalStatus.SUPERSEDED.value, updated_at=datetime.now(UTC))
        )
        res = await self._session.execute(stmt)
        return int(res.rowcount or 0)

    # --- Decisions -----------------------------------------------------------

    async def add_decision(
        self,
        *,
        proposal_id: UUID,
        decision: ProposalDecisionKind,
        approval_scope: ProposalApprovalScope,
        decider_id: UUID | None,
        policy_id: UUID | None,
        authorizing_admin_id: UUID | None,
        payload_hash: str,
        reason: str | None,
        expires_at: datetime,
        consumed_at: datetime | None = None,
    ) -> KnowledgeProposalDecisionEntity:
        row = KnowledgeProposalDecision(
            tenant_id=self._tenant_id,
            proposal_id=proposal_id,
            decision=decision.value,
            approval_scope=approval_scope.value,
            decider_id=decider_id,
            policy_id=policy_id,
            authorizing_admin_id=authorizing_admin_id,
            payload_hash=payload_hash,
            reason=reason,
            expires_at=expires_at,
            consumed_at=consumed_at,
            created_at=datetime.now(UTC),
        )
        self._session.add(row)
        await self._session.flush()
        return _to_decision(row)

    async def consume_decision(
        self,
        *,
        decision_id: UUID,
        proposal_id: UUID,
        payload_hash: str,
        now: datetime,
    ) -> KnowledgeProposalDecisionEntity | None:
        """Atomically stamp ``consumed_at`` once on an unconsumed approved decision."""
        stmt = (
            update(KnowledgeProposalDecision)
            .where(
                KnowledgeProposalDecision.tenant_id == self._tenant_id,
                KnowledgeProposalDecision.id == decision_id,
                KnowledgeProposalDecision.proposal_id == proposal_id,
                KnowledgeProposalDecision.decision == ProposalDecisionKind.APPROVED.value,
                KnowledgeProposalDecision.payload_hash == payload_hash,
                KnowledgeProposalDecision.consumed_at.is_(None),
                KnowledgeProposalDecision.expires_at > now,
            )
            .values(consumed_at=now)
            .returning(KnowledgeProposalDecision)
        )
        row = await self._session.scalar(stmt.execution_options(populate_existing=True))
        return _to_decision(row) if row is not None else None

    # --- Immutable Versions --------------------------------------------------

    async def next_version_number(self, *, target_kind: ProposalTargetKind, target_id: str) -> int:
        stmt = select(func.max(KnowledgeVersion.version)).where(
            KnowledgeVersion.tenant_id == self._tenant_id,
            KnowledgeVersion.target_kind == target_kind.value,
            KnowledgeVersion.target_id == target_id,
        )
        current = await self._session.scalar(stmt)
        return int(current or 0) + 1

    async def create_active_version(
        self,
        *,
        target_kind: ProposalTargetKind,
        target_id: str,
        audience_scope: AudienceScope,
        scope_ref: str | None,
        payload: Mapping[str, Any],
        payload_hash: str,
        provenance_roots: Sequence[ProvenanceRoot],
        proposal_id: UUID | None,
        created_by: UUID | None,
    ) -> KnowledgeVersionEntity:
        version_num = await self.next_version_number(target_kind=target_kind, target_id=target_id)
        # Deactivate any currently active version for this target first so the
        # single-active partial unique index stays satisfied.
        await self._session.execute(
            update(KnowledgeVersion)
            .where(
                KnowledgeVersion.tenant_id == self._tenant_id,
                KnowledgeVersion.target_kind == target_kind.value,
                KnowledgeVersion.target_id == target_id,
                KnowledgeVersion.is_active.is_(True),
            )
            .values(is_active=False)
        )
        row = KnowledgeVersion(
            tenant_id=self._tenant_id,
            target_kind=target_kind.value,
            target_id=target_id,
            version=version_num,
            audience_scope=audience_scope.value,
            scope_ref=scope_ref,
            payload=dict(payload),
            payload_hash=payload_hash,
            provenance_roots=[r.to_dict() for r in provenance_roots],
            proposal_id=proposal_id,
            is_active=True,
            stale_provenance=False,
            withheld=False,
            created_by=created_by,
            created_at=datetime.now(UTC),
        )
        self._session.add(row)
        await self._session.flush()
        return _to_version(row)

    async def get_active_version(
        self, *, target_kind: ProposalTargetKind, target_id: str
    ) -> KnowledgeVersionEntity | None:
        stmt = select(KnowledgeVersion).where(
            KnowledgeVersion.tenant_id == self._tenant_id,
            KnowledgeVersion.target_kind == target_kind.value,
            KnowledgeVersion.target_id == target_id,
            KnowledgeVersion.is_active.is_(True),
        )
        row = await self._session.scalar(stmt)
        return _to_version(row) if row is not None else None

    async def get_version(
        self, *, target_kind: ProposalTargetKind, target_id: str, version: int
    ) -> KnowledgeVersionEntity | None:
        stmt = select(KnowledgeVersion).where(
            KnowledgeVersion.tenant_id == self._tenant_id,
            KnowledgeVersion.target_kind == target_kind.value,
            KnowledgeVersion.target_id == target_id,
            KnowledgeVersion.version == version,
        )
        row = await self._session.scalar(stmt)
        return _to_version(row) if row is not None else None

    async def list_versions(
        self,
        *,
        target_kind: ProposalTargetKind | None = None,
        target_id: str | None = None,
        limit: int = 50,
    ) -> list[KnowledgeVersionEntity]:
        stmt = select(KnowledgeVersion).where(KnowledgeVersion.tenant_id == self._tenant_id)
        if target_kind is not None:
            stmt = stmt.where(KnowledgeVersion.target_kind == target_kind.value)
        if target_id is not None:
            stmt = stmt.where(KnowledgeVersion.target_id == target_id)
        stmt = stmt.order_by(
            KnowledgeVersion.version.desc(), KnowledgeVersion.created_at.desc()
        ).limit(limit)
        rows = await self._session.scalars(stmt)
        return [_to_version(r) for r in rows]

    async def activate_version(
        self,
        *,
        target_kind: ProposalTargetKind,
        target_id: str,
        to_version: int,
        rolled_back_from: int,
    ) -> KnowledgeVersionEntity | None:
        """Atomically repoint ``is_active`` to a previously promoted immutable version."""
        target = await self._session.scalar(
            select(KnowledgeVersion).where(
                KnowledgeVersion.tenant_id == self._tenant_id,
                KnowledgeVersion.target_kind == target_kind.value,
                KnowledgeVersion.target_id == target_id,
                KnowledgeVersion.version == to_version,
            )
        )
        if target is None:
            return None
        await self._session.execute(
            update(KnowledgeVersion)
            .where(
                KnowledgeVersion.tenant_id == self._tenant_id,
                KnowledgeVersion.target_kind == target_kind.value,
                KnowledgeVersion.target_id == target_id,
                KnowledgeVersion.is_active.is_(True),
            )
            .values(is_active=False)
        )
        target.is_active = True
        target.rolled_back_from_version = rolled_back_from
        await self._session.flush()
        return _to_version(target)

    # --- Tenant Skills -------------------------------------------------------

    async def upsert_skill_version_and_pointer(
        self,
        *,
        skill_id: str,
        version: int,
        env: SkillEnv,
        audience_scope: AudienceScope,
        scope_ref: str | None,
        payload: Mapping[str, Any],
        provenance_roots: Sequence[ProvenanceRoot],
        proposal_id: UUID | None,
        actor_id: UUID | None,
    ) -> tuple[TenantSkillVersionEntity, TenantSkillPointerEntity]:
        now = datetime.now(UTC)
        existing_ver = await self._session.scalar(
            select(TenantSkillVersion).where(
                TenantSkillVersion.tenant_id == self._tenant_id,
                TenantSkillVersion.skill_id == skill_id,
                TenantSkillVersion.version == version,
            )
        )
        if existing_ver is None:
            existing_ver = TenantSkillVersion(
                tenant_id=self._tenant_id,
                skill_id=skill_id,
                version=version,
                audience_scope=audience_scope.value,
                scope_ref=scope_ref,
                title=str(payload.get("title", skill_id)),
                family=str(payload.get("family", "Analysis")),
                triggers=list(payload.get("triggers", [])),
                input=list(payload.get("input", [])),
                output=list(payload.get("output", [])),
                example=str(payload.get("example", "")),
                required_tools=list(payload.get("required_tools", [])),
                evidence=list(payload.get("evidence", [])),
                instructions=list(payload.get("instructions", [])),
                test_fixtures=list(payload.get("test_fixtures", [])),
                provenance_roots=[r.to_dict() for r in provenance_roots],
                proposal_id=proposal_id,
                created_by=actor_id,
                created_at=now,
            )
            self._session.add(existing_ver)
            await self._session.flush()

        pointer = await self.set_skill_pointer(
            skill_id=skill_id,
            env=env,
            version=version,
            proposal_id=proposal_id,
            updated_by=actor_id,
            stale_provenance=False,
        )
        return _to_skill_version(existing_ver), pointer

    async def set_skill_pointer(
        self,
        *,
        skill_id: str,
        env: SkillEnv,
        version: int,
        proposal_id: UUID | None,
        updated_by: UUID | None,
        stale_provenance: bool = False,
        disabled: bool = False,
    ) -> TenantSkillPointerEntity:
        now = datetime.now(UTC)
        ptr = await self._session.scalar(
            select(TenantSkillPointer).where(
                TenantSkillPointer.tenant_id == self._tenant_id,
                TenantSkillPointer.skill_id == skill_id,
                TenantSkillPointer.env == env.value,
            )
        )
        if ptr is None:
            ptr = TenantSkillPointer(
                tenant_id=self._tenant_id,
                skill_id=skill_id,
                env=env.value,
                version=version,
                stale_provenance=stale_provenance,
                disabled=disabled,
                proposal_id=proposal_id,
                updated_by=updated_by,
                updated_at=now,
            )
            self._session.add(ptr)
        else:
            ptr.version = version
            ptr.stale_provenance = stale_provenance
            ptr.disabled = disabled
            ptr.proposal_id = proposal_id
            ptr.updated_by = updated_by
            ptr.updated_at = now
        await self._session.flush()
        return _to_skill_pointer(ptr)

    async def list_skill_ids(self) -> list[str]:
        stmt = (
            select(TenantSkillVersion.skill_id)
            .where(TenantSkillVersion.tenant_id == self._tenant_id)
            .distinct()
            .order_by(TenantSkillVersion.skill_id.asc())
        )
        return list(await self._session.scalars(stmt))

    async def list_skill_versions(self, skill_id: str) -> list[TenantSkillVersionEntity]:
        stmt = (
            select(TenantSkillVersion)
            .where(
                TenantSkillVersion.tenant_id == self._tenant_id,
                TenantSkillVersion.skill_id == skill_id,
            )
            .order_by(TenantSkillVersion.version.desc())
        )
        rows = await self._session.scalars(stmt)
        return [_to_skill_version(r) for r in rows]

    async def list_skill_pointers(self, skill_id: str) -> list[TenantSkillPointerEntity]:
        stmt = (
            select(TenantSkillPointer)
            .where(
                TenantSkillPointer.tenant_id == self._tenant_id,
                TenantSkillPointer.skill_id == skill_id,
            )
            .order_by(TenantSkillPointer.env.asc())
        )
        rows = await self._session.scalars(stmt)
        return [_to_skill_pointer(r) for r in rows]

    async def get_skill_pointer(
        self, skill_id: str, env: SkillEnv
    ) -> TenantSkillPointerEntity | None:
        stmt = select(TenantSkillPointer).where(
            TenantSkillPointer.tenant_id == self._tenant_id,
            TenantSkillPointer.skill_id == skill_id,
            TenantSkillPointer.env == env.value,
        )
        row = await self._session.scalar(stmt)
        return _to_skill_pointer(row) if row is not None else None

    # --- Revocation & Purge Propagation (INV-2 / ADR-0046 §4.4) --------------

    async def invalidate_open_proposals_for_root(
        self,
        *,
        root_kind: ResourceRefKind,
        root_id: str,
        reason: str,
        now: datetime,
    ) -> list[UUID]:
        """Mark provenance revoked and invalidate open proposals citing ``(root_kind, root_id)``."""
        prov_rows = list(
            await self._session.scalars(
                select(KnowledgeProposalProvenance).where(
                    KnowledgeProposalProvenance.tenant_id == self._tenant_id,
                    KnowledgeProposalProvenance.root_kind == root_kind.value,
                    KnowledgeProposalProvenance.root_id == root_id,
                )
            )
        )
        if not prov_rows:
            return []

        proposal_ids = {p.proposal_id for p in prov_rows}
        for prov_row in prov_rows:
            if prov_row.revoked_at is None:
                prov_row.revoked_at = now

        open_status_values = [s.value for s in OPEN_PROPOSAL_STATUSES]
        open_proposals = list(
            await self._session.scalars(
                select(KnowledgeProposal).where(
                    KnowledgeProposal.tenant_id == self._tenant_id,
                    KnowledgeProposal.id.in_(proposal_ids),
                    KnowledgeProposal.status.in_(open_status_values),
                )
            )
        )
        invalidated_ids: list[UUID] = []
        for prop in open_proposals:
            prop.status = ProposalStatus.INVALIDATED.value
            prop.invalidation_reason = reason
            prop.updated_at = now
            invalidated_ids.append(prop.id)
        await self._session.flush()
        return invalidated_ids

    async def mark_live_versions_for_revoked_root(
        self,
        *,
        root_kind: ResourceRefKind,
        root_id: str,
        disable_skills: bool,
    ) -> tuple[int, int]:
        """Flag/withhold live versions and mark skill pointers stale when a root is revoked."""
        live_versions = list(
            await self._session.scalars(
                select(KnowledgeVersion).where(
                    KnowledgeVersion.tenant_id == self._tenant_id,
                    KnowledgeVersion.is_active.is_(True),
                )
            )
        )
        affected_versions = 0
        affected_skill_ids: set[str] = set()
        for ver in live_versions:
            roots = ver.provenance_roots or []
            if any(
                item.get("root_kind") == root_kind.value and item.get("root_id") == root_id
                for item in roots
            ):
                ver.stale_provenance = True
                if ver.target_kind in (
                    ProposalTargetKind.KNOWLEDGE_HUB.value,
                    ProposalTargetKind.PROCESS_HUB.value,
                ):
                    ver.withheld = True
                if ver.target_kind == ProposalTargetKind.TENANT_SKILL.value:
                    affected_skill_ids.add(ver.target_id)
                affected_versions += 1

        affected_pointers = 0
        if affected_skill_ids:
            pointers = list(
                await self._session.scalars(
                    select(TenantSkillPointer).where(
                        TenantSkillPointer.tenant_id == self._tenant_id,
                        TenantSkillPointer.skill_id.in_(affected_skill_ids),
                    )
                )
            )
            now = datetime.now(UTC)
            for ptr in pointers:
                ptr.stale_provenance = True
                if disable_skills:
                    ptr.disabled = True
                ptr.updated_at = now
                affected_pointers += 1

        await self._session.flush()
        return affected_versions, affected_pointers
