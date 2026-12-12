"""Knowledge Factory orchestration service (ADR-0046, #1099).

Enforces:
- INV-1 tenant isolation (cross-tenant -> 404 via tenant-scoped repo + denials).
- INV-2 audience & provenance isolation (private flags never exposed across users;
  inaccessible or revoked roots fail closed).
- INV-5 role-based authorization (policy updates, org approvals, org rollbacks
  require admin role -> 403 + durable ``permission.denied`` audit).
- INV-6 content-free durable audit events on every state mutation and denial.
- INV-7 canonical-hash binding, single-use decision consumption, requester !=
  approver for human review, and configurable ``auto_approve`` / ``confirm_writes`` /
  ``confirm_all`` posture bounded by deployment ``KNOWLEDGE_MIN_APPROVAL_POSTURE``.
- INV-8 input validation (422) and state machine enforcement (409).
"""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from app.db.ids import uuid7
from app.db.knowledge_factory import KnowledgeFactoryRepository
from app.db.repositories import (
    CollectionRepository,
    DocumentRepository,
    GrantRepository,
    GroupRepository,
)
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AuditOutcome, Role
from app.domain.knowledge_factory import (
    PROPOSAL_REQUIRES_STAGING_TARGETS,
    AudienceScope,
    AuthorConsentRef,
    FlagCategory,
    FlagSeverity,
    FlagSource,
    FlagStatus,
    KnowledgeDomainValidationError,
    KnowledgeFactoryPolicyEntity,
    KnowledgeFlagEntity,
    KnowledgeProposalEntity,
    KnowledgeStateConflictError,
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
    assert_valid_flag_transition,
    assert_valid_proposal_transition,
    check_auto_approve_eligibility,
    compute_dedup_key,
    compute_payload_hash,
    effective_approval_posture,
    narrowest_audience_scope,
    validate_flag_summary,
    validate_policy_update,
    validate_provenance_roots,
    validate_resource_refs,
    validate_subject_key,
)
from app.domain.tools import ApprovalMode, narrow_approval_mode
from app.services.audit import AuditSink, PermissionDeniedContext, audited_resource
from app.services.knowledge_factory.adapters import (
    KnowledgeTargetAdapter,
    default_adapter_registry,
    scope_allows_read,
)
from app.services.knowledge_factory.revocation import RevocationImpact, propagate_root_revocation


@dataclass(frozen=True, slots=True)
class PolicyView:
    policy: KnowledgeFactoryPolicyEntity
    deployment_min_posture: ApprovalMode
    effective_posture: ApprovalMode


@dataclass(frozen=True, slots=True)
class PromotionResult:
    proposal: KnowledgeProposalEntity
    version: KnowledgeVersionEntity
    approval_scope: ProposalApprovalScope


@dataclass(frozen=True, slots=True)
class RollbackResult:
    target_kind: ProposalTargetKind
    target_id: str
    from_version: int
    to_version: int
    version: KnowledgeVersionEntity


@dataclass(frozen=True, slots=True)
class TenantSkillDetailResult:
    skill_id: str
    pointers: tuple[TenantSkillPointerEntity, ...]
    versions: tuple[TenantSkillVersionEntity, ...]


def _parse_uuid_or_none(raw: str) -> UUID | None:
    try:
        return UUID(raw)
    except ValueError:
        return None


def _recompute_proposal_hash(proposal: KnowledgeProposalEntity) -> str:
    return compute_payload_hash(
        tenant_id=proposal.tenant_id,
        proposal_id=proposal.id,
        target_kind=proposal.target_kind,
        target_id=proposal.target_id,
        base_revision=proposal.base_revision,
        operation=proposal.operation,
        exact_diff=proposal.exact_diff,
        audience_scope=proposal.audience_scope,
        audience_revision=proposal.audience_revision,
        provenance_roots=proposal.provenance_roots,
        author_consent_refs=proposal.author_consent_refs,
        eval_gate_digest=proposal.eval_gate_digest,
        nonce=proposal.nonce,
        expires_at=proposal.expires_at,
    )


class KnowledgeFactoryService:
    """Tenant-scoped application service for Knowledge Factory operations."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        audit: AuditSink,
        denials: PermissionDeniedContext,
        request_id: str,
        source_ip: str,
        deployment_min_posture: ApprovalMode = ApprovalMode.AUTO_APPROVE,
        proposal_ttl_seconds: int = 86_400,
        adapters: Mapping[ProposalTargetKind, KnowledgeTargetAdapter] | None = None,
    ) -> None:
        self._session = session
        self._tenant_id = tenant_id
        self._audit = audit
        self._denials = denials
        self._request_id = request_id
        self._source_ip = source_ip
        self._deployment_min_posture = deployment_min_posture
        self._proposal_ttl_seconds = proposal_ttl_seconds
        self._repo = KnowledgeFactoryRepository(session, tenant_id)
        self._adapters: Mapping[ProposalTargetKind, KnowledgeTargetAdapter] = (
            adapters if adapters is not None else default_adapter_registry()
        )

    # --- Helpers -------------------------------------------------------------

    def _default_policy(self) -> KnowledgeFactoryPolicyEntity:
        return KnowledgeFactoryPolicyEntity(
            id=None,
            tenant_id=self._tenant_id,
            enabled=True,
            approval_posture=self._deployment_min_posture,
            target_overrides={},
            scope_overrides={},
            require_approval_for_rollback=False,
            disable_skill_on_root_revocation=False,
            k_anonymity_min_users=3,
            curator_max_proposals_per_run=10,
            updated_by=None,
            updated_at=datetime.now(UTC),
        )

    async def _load_policy(self) -> KnowledgeFactoryPolicyEntity:
        row = await self._repo.get_policy()
        return row if row is not None else self._default_policy()

    async def _user_grants(self, user_id: UUID) -> tuple[frozenset[UUID], frozenset[UUID]]:
        group_ids = await GroupRepository(self._session, self._tenant_id).group_ids_for_user(
            user_id
        )
        return await GrantRepository(self._session, self._tenant_id).granted_resource_ids(
            user_id, group_ids=group_ids
        )

    async def _can_read_document(
        self,
        doc_id_str: str,
        *,
        principal: Principal,
        granted_docs: frozenset[UUID],
        granted_cols: frozenset[UUID],
    ) -> tuple[bool, AudienceScope]:
        doc_uuid = _parse_uuid_or_none(doc_id_str)
        if doc_uuid is None:
            return False, AudienceScope.PERSONAL
        doc = await DocumentRepository(self._session, self._tenant_id).get(doc_uuid)
        if doc is None:
            return False, AudienceScope.PERSONAL
        allowed = (
            doc.owner_id == principal.user_id
            or doc.id in granted_docs
            or (doc.collection_id is not None and doc.collection_id in granted_cols)
        )
        if not allowed:
            return False, AudienceScope.PERSONAL
        if doc.collection_id is not None:
            return True, AudienceScope.COLLECTION
        return True, AudienceScope.PERSONAL

    async def _can_read_collection(
        self,
        col_id_str: str,
        *,
        principal: Principal,
        granted_cols: frozenset[UUID],
    ) -> bool:
        col_uuid = _parse_uuid_or_none(col_id_str)
        if col_uuid is None:
            return False
        col = await CollectionRepository(self._session, self._tenant_id).get(col_uuid)
        if col is None:
            return False
        return (
            col.owner_id == principal.user_id
            or col.id in granted_cols
            or principal.has_role(Role.ADMIN)
        )

    async def _is_scope_approver(
        self,
        principal: Principal,
        *,
        audience_scope: AudienceScope,
        scope_ref: str | None,
    ) -> bool:
        if principal.has_role(Role.ADMIN):
            return True
        if audience_scope is AudienceScope.ORG:
            return False
        if audience_scope is AudienceScope.COLLECTION and scope_ref:
            col_uuid = _parse_uuid_or_none(scope_ref)
            if col_uuid is not None:
                col = await CollectionRepository(self._session, self._tenant_id).get(col_uuid)
                if col is not None and col.owner_id == principal.user_id:
                    return True
            return False
        if audience_scope is AudienceScope.PERSONAL:
            return True
        return False

    async def _assert_destination_role(
        self,
        principal: Principal,
        *,
        audience_scope: AudienceScope,
        scope_ref: str | None,
        action_label: str,
    ) -> None:
        if not await self._is_scope_approver(
            principal, audience_scope=audience_scope, scope_ref=scope_ref
        ):
            raise ForbiddenError(
                f"Insufficient role to {action_label} for scope '{audience_scope.value}'.",
                code="insufficient_role",
            )

    async def _verify_proposal_provenance_live(
        self,
        proposal: KnowledgeProposalEntity,
        *,
        principal: Principal,
    ) -> None:
        """Verify every provenance root is unrevoked and readable; else invalidate -> 409."""
        revoked_roots = [r for r in proposal.provenance_roots if r.revoked_at is not None]
        if revoked_roots:
            await self._invalidate_proposal(
                proposal,
                principal=principal,
                reason="root_revoked",
                affected_root_count=len(revoked_roots),
            )
            raise ConflictError(
                "Proposal has been invalidated because a cited provenance root was revoked.",
                code="provenance_root_revoked",
            )

        if not proposal.provenance_roots:
            return

        granted_docs, granted_cols = await self._user_grants(principal.user_id)
        inaccessible = 0
        for root in proposal.provenance_roots:
            if root.root_kind is ResourceRefKind.DOCUMENT:
                ok, _ = await self._can_read_document(
                    root.root_id,
                    principal=principal,
                    granted_docs=granted_docs,
                    granted_cols=granted_cols,
                )
                if not ok:
                    inaccessible += 1
            elif root.root_kind is ResourceRefKind.COLLECTION:
                ok = await self._can_read_collection(
                    root.root_id,
                    principal=principal,
                    granted_cols=granted_cols,
                )
                if not ok:
                    inaccessible += 1

        if inaccessible > 0:
            await self._invalidate_proposal(
                proposal,
                principal=principal,
                reason="root_revoked",
                affected_root_count=inaccessible,
            )
            raise ConflictError(
                "Proposal invalidated: one or more provenance roots are no longer accessible.",
                code="provenance_root_inaccessible",
            )

    async def _invalidate_proposal(
        self,
        proposal: KnowledgeProposalEntity,
        *,
        principal: Principal,
        reason: str,
        affected_root_count: int,
    ) -> None:
        if proposal.status is not ProposalStatus.INVALIDATED:
            await self._repo.update_proposal_status(
                proposal.id,
                status=ProposalStatus.INVALIDATED,
                invalidation_reason=reason,
            )
            await self._session.commit()
        await self._audit.emit(
            action=AuditAction.KNOWLEDGE_PROPOSAL_INVALIDATED,
            actor=AuditActor.user(principal.user_id),
            resource_type="knowledge_proposal",
            resource_id=str(proposal.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "proposal_id": str(proposal.id),
                "reason": reason,
                "affected_root_count": affected_root_count,
            },
            durable=True,
        )

    # --- Policy --------------------------------------------------------------

    async def get_policy(self, principal: Principal) -> PolicyView:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        policy = await self._load_policy()
        effective = narrow_approval_mode(self._deployment_min_posture, policy.approval_posture)
        return PolicyView(
            policy=policy,
            deployment_min_posture=self._deployment_min_posture,
            effective_posture=effective,
        )

    async def update_policy(
        self,
        principal: Principal,
        *,
        enabled: bool | None = None,
        approval_posture: ApprovalMode | None = None,
        target_overrides: Mapping[str, str] | None = None,
        scope_overrides: Mapping[str, str] | None = None,
        require_approval_for_rollback: bool | None = None,
        disable_skill_on_root_revocation: bool | None = None,
        k_anonymity_min_users: int | None = None,
        curator_max_proposals_per_run: int | None = None,
    ) -> PolicyView:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        if not principal.has_role(Role.ADMIN):
            await self._denials.emit(
                resource_type="knowledge_factory_policy",
                resource_id=str(self._tenant_id),
                attempted_action="knowledge.policy.update",
                reason="missing_required_role",
                required_roles=(Role.ADMIN.value,),
            )
            raise ForbiddenError("Admin role required to update Knowledge Factory policy.")

        current = await self._load_policy()
        next_enabled = current.enabled if enabled is None else enabled
        next_posture = current.approval_posture if approval_posture is None else approval_posture
        raw_targets = (
            {k: v.value for k, v in current.target_overrides.items()}
            if target_overrides is None
            else dict(target_overrides)
        )
        raw_scopes = (
            {k: v.value for k, v in current.scope_overrides.items()}
            if scope_overrides is None
            else dict(scope_overrides)
        )
        next_rollback_req = (
            current.require_approval_for_rollback
            if require_approval_for_rollback is None
            else require_approval_for_rollback
        )
        next_disable_skill = (
            current.disable_skill_on_root_revocation
            if disable_skill_on_root_revocation is None
            else disable_skill_on_root_revocation
        )
        next_k = (
            current.k_anonymity_min_users
            if k_anonymity_min_users is None
            else k_anonymity_min_users
        )
        next_max_props = (
            current.curator_max_proposals_per_run
            if curator_max_proposals_per_run is None
            else curator_max_proposals_per_run
        )

        try:
            parsed_targets, parsed_scopes = validate_policy_update(
                deployment_floor=self._deployment_min_posture,
                approval_posture=next_posture,
                target_overrides=raw_targets,
                scope_overrides=raw_scopes,
                k_anonymity_min_users=next_k,
                curator_max_proposals_per_run=next_max_props,
            )
        except KnowledgeDomainValidationError as exc:
            raise ValidationError(str(exc), code=exc.code) from exc

        changed_fields: list[str] = []
        if enabled is not None:
            changed_fields.append("enabled")
        if approval_posture is not None:
            changed_fields.append("approval_posture")
        if target_overrides is not None:
            changed_fields.append("target_overrides")
        if scope_overrides is not None:
            changed_fields.append("scope_overrides")
        if require_approval_for_rollback is not None:
            changed_fields.append("require_approval_for_rollback")
        if disable_skill_on_root_revocation is not None:
            changed_fields.append("disable_skill_on_root_revocation")
        if k_anonymity_min_users is not None:
            changed_fields.append("k_anonymity_min_users")
        if curator_max_proposals_per_run is not None:
            changed_fields.append("curator_max_proposals_per_run")

        updated = await self._repo.upsert_policy(
            enabled=next_enabled,
            approval_posture=next_posture,
            target_overrides=parsed_targets,
            scope_overrides=parsed_scopes,
            require_approval_for_rollback=next_rollback_req,
            disable_skill_on_root_revocation=next_disable_skill,
            k_anonymity_min_users=next_k,
            curator_max_proposals_per_run=next_max_props,
            updated_by=principal.user_id,
        )
        await self._audit.emit(
            action=AuditAction.KNOWLEDGE_POLICY_UPDATED,
            actor=AuditActor.user(principal.user_id),
            resource_type="knowledge_factory_policy",
            resource_id=str(updated.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "policy_id": str(updated.id),
                "approval_posture": updated.approval_posture.value,
                "enabled": updated.enabled,
                "changed_fields": changed_fields,
            },
        )
        effective = narrow_approval_mode(self._deployment_min_posture, updated.approval_posture)
        return PolicyView(
            policy=updated,
            deployment_min_posture=self._deployment_min_posture,
            effective_posture=effective,
        )

    # --- Flags (Signal Ledger) -----------------------------------------------

    async def create_flag(
        self,
        principal: Principal,
        *,
        category: FlagCategory,
        summary: str,
        severity: FlagSeverity = FlagSeverity.MEDIUM,
        subject_key: str | None = None,
        resource_refs: Sequence[ResourceRef] = (),
        source: FlagSource = FlagSource.MANUAL,
        audience_scope: AudienceScope = AudienceScope.PERSONAL,
        collection_scope_id: UUID | None = None,
        space_scope_id: UUID | None = None,
        session_id: UUID | None = None,
        message_id: UUID | None = None,
        run_id: UUID | None = None,
        assistant_id: UUID | None = None,
    ) -> KnowledgeFlagEntity:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        try:
            clean_summary = validate_flag_summary(summary)
            clean_subject = validate_subject_key(subject_key)
            clean_refs = validate_resource_refs(resource_refs)
        except KnowledgeDomainValidationError as exc:
            raise ValidationError(str(exc), code=exc.code) from exc

        # Validate every resource_ref against principal's current permissions (INV-1/INV-2).
        granted_docs, granted_cols = await self._user_grants(principal.user_id)
        derived_scopes: list[AudienceScope] = [audience_scope]
        derived_col_id = collection_scope_id
        derived_space_id = space_scope_id

        if audience_scope is AudienceScope.COLLECTION:
            if collection_scope_id is None:
                raise ValidationError(
                    "collection_scope_id is required when audience_scope='collection'.",
                    code="missing_collection_scope_id",
                )
            if not await self._can_read_collection(
                str(collection_scope_id), principal=principal, granted_cols=granted_cols
            ):
                await self._denials.emit(
                    resource_type="collection",
                    resource_id=str(collection_scope_id),
                    attempted_action="knowledge.flag.create",
                    reason="resource_not_accessible",
                )
                raise NotFoundError("Referenced resource not found.")
        elif audience_scope is AudienceScope.SPACE:
            if space_scope_id is None:
                raise ValidationError(
                    "space_scope_id is required when audience_scope='space'.",
                    code="missing_space_scope_id",
                )
        else:
            derived_col_id = None
            derived_space_id = None

        for ref in clean_refs:
            if ref.kind is ResourceRefKind.DOCUMENT:
                ok, doc_scope = await self._can_read_document(
                    ref.id,
                    principal=principal,
                    granted_docs=granted_docs,
                    granted_cols=granted_cols,
                )
                if not ok:
                    await self._denials.emit(
                        resource_type="document",
                        resource_id=ref.id,
                        attempted_action="knowledge.flag.create",
                        reason="resource_not_accessible",
                    )
                    raise NotFoundError("Referenced resource not found.")
                derived_scopes.append(doc_scope)
                if doc_scope is AudienceScope.PERSONAL:
                    derived_col_id = None
                    derived_space_id = None
                elif doc_scope is AudienceScope.COLLECTION and derived_col_id is None:
                    doc_uuid = _parse_uuid_or_none(ref.id)
                    if doc_uuid is not None:
                        doc = await DocumentRepository(self._session, self._tenant_id).get(doc_uuid)
                        if doc is not None and doc.collection_id is not None:
                            derived_col_id = doc.collection_id
                            derived_space_id = None
            elif ref.kind is ResourceRefKind.COLLECTION:
                if not await self._can_read_collection(
                    ref.id, principal=principal, granted_cols=granted_cols
                ):
                    await self._denials.emit(
                        resource_type="collection",
                        resource_id=ref.id,
                        attempted_action="knowledge.flag.create",
                        reason="resource_not_accessible",
                    )
                    raise NotFoundError("Referenced resource not found.")
                derived_scopes.append(AudienceScope.COLLECTION)
                if derived_col_id is None:
                    derived_col_id = _parse_uuid_or_none(ref.id)
                    derived_space_id = None

        effective_scope = narrowest_audience_scope(*derived_scopes)
        if effective_scope is AudienceScope.PERSONAL:
            derived_col_id = None
            derived_space_id = None
        elif effective_scope is AudienceScope.COLLECTION:
            derived_space_id = None
            if derived_col_id is None:
                effective_scope = AudienceScope.PERSONAL
        elif effective_scope is AudienceScope.SPACE:
            derived_col_id = None
        else:
            derived_col_id = None
            derived_space_id = None

        flag = await self._repo.create_flag(
            category=category,
            severity=severity,
            summary=clean_summary,
            subject_key=clean_subject,
            resource_refs=clean_refs,
            source=source,
            audience_scope=effective_scope,
            collection_scope_id=derived_col_id,
            space_scope_id=derived_space_id,
            group_scope_id=None,
            raised_by_user_id=principal.user_id,
            session_id=session_id,
            message_id=message_id,
            run_id=run_id,
            assistant_id=assistant_id,
        )
        await self._audit.emit(
            action=AuditAction.KNOWLEDGE_FLAG_CREATED,
            actor=AuditActor.user(principal.user_id),
            resource_type="knowledge_flag",
            resource_id=str(flag.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "flag_id": str(flag.id),
                "category": flag.category.value,
                "audience_scope": flag.audience_scope.value,
                "source": flag.source.value,
                "resource_ref_count": len(flag.resource_refs),
            },
        )
        return flag

    async def list_flags(
        self,
        principal: Principal,
        *,
        status: FlagStatus | None = None,
        category: FlagCategory | None = None,
        audience_scope: AudienceScope | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[KnowledgeFlagEntity]:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        rows = await self._repo.list_flags(
            status=status,
            category=category,
            audience_scope=audience_scope,
            limit=limit,
            offset=offset,
        )
        _, granted_cols = await self._user_grants(principal.user_id)
        is_admin = principal.has_role(Role.ADMIN)
        return [
            row
            for row in rows
            if scope_allows_read(
                scope=row.audience_scope,
                owner_user_id=row.raised_by_user_id,
                viewer_user_id=principal.user_id,
                is_admin=is_admin,
                granted_collection_ids=granted_cols,
                collection_scope_id=row.collection_scope_id,
            )
        ]

    @audited_resource("knowledge.flag.read", "knowledge_flag", "flag_id")
    async def get_flag(self, principal: Principal, flag_id: UUID) -> KnowledgeFlagEntity:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        flag = await self._repo.get_flag(flag_id)
        if flag is None:
            raise NotFoundError("Knowledge flag not found.")
        _, granted_cols = await self._user_grants(principal.user_id)
        if not scope_allows_read(
            scope=flag.audience_scope,
            owner_user_id=flag.raised_by_user_id,
            viewer_user_id=principal.user_id,
            is_admin=principal.has_role(Role.ADMIN),
            granted_collection_ids=granted_cols,
            collection_scope_id=flag.collection_scope_id,
        ):
            raise NotFoundError("Knowledge flag not found.")
        return flag

    @audited_resource("knowledge.flag.triage", "knowledge_flag", "flag_id")
    async def triage_flag(
        self,
        principal: Principal,
        flag_id: UUID,
        *,
        status: FlagStatus,
        assigned_to_user_id: UUID | None = None,
        linked_proposal_id: UUID | None = None,
        triage_note: str | None = None,
        update_assignee: bool = False,
        update_proposal: bool = False,
        update_note: bool = False,
    ) -> KnowledgeFlagEntity:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        flag = await self._repo.get_flag(flag_id)
        if flag is None:
            raise NotFoundError("Knowledge flag not found.")
        _, granted_cols = await self._user_grants(principal.user_id)
        if not scope_allows_read(
            scope=flag.audience_scope,
            owner_user_id=flag.raised_by_user_id,
            viewer_user_id=principal.user_id,
            is_admin=principal.has_role(Role.ADMIN),
            granted_collection_ids=granted_cols,
            collection_scope_id=flag.collection_scope_id,
        ):
            raise NotFoundError("Knowledge flag not found.")

        # Author may dismiss/resolve their own personal flag; shared flags require admin/owner.
        is_owner = flag.raised_by_user_id == principal.user_id
        if flag.audience_scope is AudienceScope.ORG and not (
            principal.has_role(Role.ADMIN) or (is_owner and status is FlagStatus.DISMISSED)
        ):
            raise ForbiddenError("Admin role required to triage org-scoped knowledge flags.")

        try:
            assert_valid_flag_transition(flag.status, status)
        except KnowledgeStateConflictError as exc:
            raise ConflictError(str(exc), code=exc.code) from exc

        if linked_proposal_id is not None:
            linked = await self._repo.get_proposal(linked_proposal_id)
            if linked is None:
                raise NotFoundError("Linked knowledge proposal not found.")

        updated = await self._repo.update_flag_triage(
            flag_id,
            status=status,
            assigned_to_user_id=assigned_to_user_id,
            linked_proposal_id=linked_proposal_id,
            triage_note=triage_note,
            update_assignee=update_assignee,
            update_proposal=update_proposal,
            update_note=update_note,
        )
        if updated is None:
            raise NotFoundError("Knowledge flag not found.")

        await self._audit.emit(
            action=AuditAction.KNOWLEDGE_FLAG_TRIAGED,
            actor=AuditActor.user(principal.user_id),
            resource_type="knowledge_flag",
            resource_id=str(updated.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "flag_id": str(updated.id),
                "from_status": flag.status.value,
                "to_status": updated.status.value,
                "proposal_id": str(updated.linked_proposal_id)
                if updated.linked_proposal_id is not None
                else None,
            },
        )
        return updated

    # --- Proposals -----------------------------------------------------------

    async def create_proposal(
        self,
        principal: Principal,
        *,
        target_kind: ProposalTargetKind,
        target_id: str,
        operation: ProposalOperation,
        audience_scope: AudienceScope,
        title: str,
        exact_diff: Mapping[str, Any],
        base_revision: int | None = None,
        scope_ref: str | None = None,
        summary: str = "",
        provenance_roots: Sequence[ProvenanceRoot] = (),
        author_consent_refs: Sequence[AuthorConsentRef] = (),
        requires_human_resolution: bool = False,
        conflict_markers: Sequence[str] = (),
        source: ProposalSource = ProposalSource.MANUAL,
        flag_ids: Sequence[UUID] = (),
    ) -> KnowledgeProposalEntity:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        try:
            clean_roots = validate_provenance_roots(provenance_roots)
            adapter = self._adapters[target_kind]
            validation = adapter.validate_diff(
                target_id=target_id,
                exact_diff=exact_diff,
                provenance_roots=clean_roots,
            )
        except KnowledgeDomainValidationError as exc:
            raise ValidationError(str(exc), code=exc.code) from exc

        # Verify caller has access to every referenced document/collection root (INV-2).
        if clean_roots:
            granted_docs, granted_cols = await self._user_grants(principal.user_id)
            for root in clean_roots:
                if root.root_kind is ResourceRefKind.DOCUMENT:
                    ok, _ = await self._can_read_document(
                        root.root_id,
                        principal=principal,
                        granted_docs=granted_docs,
                        granted_cols=granted_cols,
                    )
                    if not ok:
                        await self._denials.emit(
                            resource_type="document",
                            resource_id=root.root_id,
                            attempted_action="knowledge.proposal.create",
                            reason="provenance_root_inaccessible",
                        )
                        raise NotFoundError("Referenced provenance root not found.")
                elif root.root_kind is ResourceRefKind.COLLECTION:
                    if not await self._can_read_collection(
                        root.root_id, principal=principal, granted_cols=granted_cols
                    ):
                        await self._denials.emit(
                            resource_type="collection",
                            resource_id=root.root_id,
                            attempted_action="knowledge.proposal.create",
                            reason="provenance_root_inaccessible",
                        )
                        raise NotFoundError("Referenced provenance root not found.")

        proposal_id = uuid7()
        nonce = secrets.token_hex(16)
        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=self._proposal_ttl_seconds)
        dedup_key = compute_dedup_key(
            tenant_id=self._tenant_id,
            audience_scope=audience_scope,
            scope_ref=scope_ref,
            target_kind=target_kind,
            target_id=target_id,
            normalized_topic=title,
        )
        payload_hash = compute_payload_hash(
            tenant_id=self._tenant_id,
            proposal_id=proposal_id,
            target_kind=target_kind,
            target_id=target_id,
            base_revision=base_revision,
            operation=operation,
            exact_diff=validation.normalized_diff,
            audience_scope=audience_scope,
            audience_revision=1,
            provenance_roots=clean_roots,
            author_consent_refs=author_consent_refs,
            eval_gate_digest=None,
            nonce=nonce,
            expires_at=expires_at,
        )

        proposal = await self._repo.create_proposal(
            proposal_id=proposal_id,
            target_kind=target_kind,
            target_id=target_id,
            base_revision=base_revision,
            operation=operation,
            audience_scope=audience_scope,
            scope_ref=scope_ref,
            audience_revision=1,
            title=title.strip(),
            summary=summary.strip(),
            exact_diff=validation.normalized_diff,
            author_consent_refs=author_consent_refs,
            requires_human_resolution=requires_human_resolution,
            conflict_markers=conflict_markers,
            source=source,
            dedup_key=dedup_key,
            nonce=nonce,
            payload_hash=payload_hash,
            requester_id=principal.user_id,
            expires_at=expires_at,
            provenance_roots=clean_roots,
        )

        # Link any supplied tenant-visible flags to this proposal.
        for flag_id in flag_ids:
            flag = await self._repo.get_flag(flag_id)
            if flag is not None and flag.status in (
                FlagStatus.OPEN,
                FlagStatus.TRIAGED,
                FlagStatus.ASSIGNED,
            ):
                await self._repo.update_flag_triage(
                    flag_id,
                    status=FlagStatus.LINKED_TO_PROPOSAL,
                    assigned_to_user_id=None,
                    linked_proposal_id=proposal.id,
                    triage_note=None,
                    update_proposal=True,
                )

        await self._audit.emit(
            action=AuditAction.KNOWLEDGE_PROPOSAL_CREATED,
            actor=AuditActor.user(principal.user_id),
            resource_type="knowledge_proposal",
            resource_id=str(proposal.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "proposal_id": str(proposal.id),
                "target_kind": proposal.target_kind.value,
                "target_id": proposal.target_id,
                "base_revision": proposal.base_revision,
                "audience_scope": proposal.audience_scope.value,
                "payload_hash": proposal.payload_hash,
                "provenance_root_count": len(proposal.provenance_roots),
                "source": proposal.source.value,
                "requires_human_resolution": proposal.requires_human_resolution,
            },
        )
        return proposal

    async def list_proposals(
        self,
        principal: Principal,
        *,
        status: ProposalStatus | None = None,
        target_kind: ProposalTargetKind | None = None,
        audience_scope: AudienceScope | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[KnowledgeProposalEntity]:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        rows = await self._repo.list_proposals(
            status=status,
            target_kind=target_kind,
            audience_scope=audience_scope,
            limit=limit,
            offset=offset,
        )
        _, granted_cols = await self._user_grants(principal.user_id)
        is_admin = principal.has_role(Role.ADMIN)
        return [
            row
            for row in rows
            if scope_allows_read(
                scope=row.audience_scope,
                owner_user_id=row.requester_id,
                viewer_user_id=principal.user_id,
                is_admin=is_admin,
                granted_collection_ids=granted_cols,
                collection_scope_id=_parse_uuid_or_none(row.scope_ref) if row.scope_ref else None,
            )
        ]

    @audited_resource("knowledge.proposal.read", "knowledge_proposal", "proposal_id")
    async def get_proposal(
        self, principal: Principal, proposal_id: UUID
    ) -> KnowledgeProposalEntity:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        proposal = await self._repo.get_proposal(proposal_id)
        if proposal is None:
            raise NotFoundError("Knowledge proposal not found.")
        _, granted_cols = await self._user_grants(principal.user_id)
        if not scope_allows_read(
            scope=proposal.audience_scope,
            owner_user_id=proposal.requester_id,
            viewer_user_id=principal.user_id,
            is_admin=principal.has_role(Role.ADMIN),
            granted_collection_ids=granted_cols,
            collection_scope_id=_parse_uuid_or_none(proposal.scope_ref)
            if proposal.scope_ref
            else None,
        ):
            raise NotFoundError("Knowledge proposal not found.")
        return proposal

    @audited_resource("knowledge.proposal.stage", "knowledge_proposal", "proposal_id")
    async def stage_proposal(
        self,
        principal: Principal,
        proposal_id: UUID,
        *,
        eval_passed: bool = True,
        eval_summary: str | None = None,
    ) -> KnowledgeProposalEntity:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        proposal = await self._repo.get_proposal(proposal_id, for_update=True)
        if proposal is None:
            raise NotFoundError("Knowledge proposal not found.")

        policy = await self._load_policy()
        posture = effective_approval_posture(
            policy,
            target_kind=proposal.target_kind,
            audience_scope=proposal.audience_scope,
            deployment_floor=self._deployment_min_posture,
        )
        if posture is ApprovalMode.CONFIRM_ALL:
            await self._assert_destination_role(
                principal,
                audience_scope=proposal.audience_scope,
                scope_ref=proposal.scope_ref,
                action_label="stage proposals under confirm_all posture",
            )
            if proposal.requester_id is not None and proposal.requester_id == principal.user_id:
                raise ForbiddenError(
                    "Self-staging is forbidden under confirm_all approval posture.",
                    code="self_approval_forbidden",
                )

        try:
            assert_valid_proposal_transition(proposal.status, ProposalStatus.STAGED)
        except KnowledgeStateConflictError as exc:
            raise ConflictError(str(exc), code=exc.code) from exc

        await self._verify_proposal_provenance_live(proposal, principal=principal)

        adapter = self._adapters[proposal.target_kind]
        try:
            gate = adapter.run_staging_gate(
                proposal=proposal, eval_passed=eval_passed, eval_summary=eval_summary
            )
        except KnowledgeDomainValidationError as exc:
            raise ValidationError(str(exc), code=exc.code) from exc

        new_hash = compute_payload_hash(
            tenant_id=proposal.tenant_id,
            proposal_id=proposal.id,
            target_kind=proposal.target_kind,
            target_id=proposal.target_id,
            base_revision=proposal.base_revision,
            operation=proposal.operation,
            exact_diff=proposal.exact_diff,
            audience_scope=proposal.audience_scope,
            audience_revision=proposal.audience_revision,
            provenance_roots=proposal.provenance_roots,
            author_consent_refs=proposal.author_consent_refs,
            eval_gate_digest=gate.digest,
            nonce=proposal.nonce,
            expires_at=proposal.expires_at,
        )
        updated = await self._repo.update_proposal_staging(
            proposal.id,
            eval_gate_digest=gate.digest,
            eval_passed=gate.passed,
            payload_hash=new_hash,
            status=ProposalStatus.STAGED,
        )
        assert updated is not None

        if proposal.target_kind is ProposalTargetKind.TENANT_SKILL:
            next_ver = await self._repo.next_version_number(
                target_kind=ProposalTargetKind.TENANT_SKILL,
                target_id=proposal.target_id,
            )
            await self._repo.upsert_skill_version_and_pointer(
                skill_id=proposal.target_id,
                version=next_ver,
                env=SkillEnv.STAGED,
                audience_scope=proposal.audience_scope,
                scope_ref=proposal.scope_ref,
                payload=proposal.exact_diff,
                provenance_roots=proposal.provenance_roots,
                proposal_id=proposal.id,
                actor_id=principal.user_id,
            )

        await self._audit.emit(
            action=AuditAction.KNOWLEDGE_PROPOSAL_STAGED,
            actor=AuditActor.user(principal.user_id),
            resource_type="knowledge_proposal",
            resource_id=str(updated.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "proposal_id": str(updated.id),
                "target_kind": updated.target_kind.value,
                "eval_gate_digest": gate.digest,
                "eval_passed": gate.passed,
            },
        )
        return updated

    @audited_resource("knowledge.proposal.submit", "knowledge_proposal", "proposal_id")
    async def submit_proposal(
        self, principal: Principal, proposal_id: UUID
    ) -> KnowledgeProposalEntity:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        proposal = await self._repo.get_proposal(proposal_id, for_update=True)
        if proposal is None:
            raise NotFoundError("Knowledge proposal not found.")

        try:
            assert_valid_proposal_transition(proposal.status, ProposalStatus.PENDING_APPROVAL)
        except KnowledgeStateConflictError as exc:
            raise ConflictError(str(exc), code=exc.code) from exc

        if (
            proposal.target_kind in PROPOSAL_REQUIRES_STAGING_TARGETS
            and proposal.status is ProposalStatus.DRAFT
        ):
            raise ConflictError(
                f"Target kind '{proposal.target_kind.value}' must pass staging before review.",
                code="staging_eval_gate_required",
            )

        await self._verify_proposal_provenance_live(proposal, principal=principal)
        updated = await self._repo.update_proposal_status(
            proposal.id, status=ProposalStatus.PENDING_APPROVAL
        )
        assert updated is not None
        return updated

    @audited_resource("knowledge.proposal.decide", "knowledge_proposal", "proposal_id")
    async def decide_proposal(
        self,
        principal: Principal,
        proposal_id: UUID,
        *,
        decision: ProposalDecisionKind,
        payload_hash: str,
        reason: str | None = None,
    ) -> KnowledgeProposalEntity:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        proposal = await self._repo.get_proposal(proposal_id, for_update=True)
        if proposal is None:
            raise NotFoundError("Knowledge proposal not found.")

        await self._assert_destination_role(
            principal,
            audience_scope=proposal.audience_scope,
            scope_ref=proposal.scope_ref,
            action_label="decide knowledge proposals",
        )

        target_status = (
            ProposalStatus.APPROVED
            if decision is ProposalDecisionKind.APPROVED
            else ProposalStatus.REJECTED
        )
        try:
            assert_valid_proposal_transition(proposal.status, target_status)
        except KnowledgeStateConflictError as exc:
            raise ConflictError(str(exc), code=exc.code) from exc

        now = datetime.now(UTC)
        if now >= proposal.expires_at:
            await self._repo.update_proposal_status(
                proposal.id, status=ProposalStatus.EXPIRED, invalidation_reason="expired"
            )
            await self._session.commit()
            raise ConflictError("Knowledge proposal has expired.", code="proposal_expired")

        # Self-approval forbidden for human review (INV-7 / ADR-0046 T3).
        if (
            decision is ProposalDecisionKind.APPROVED
            and proposal.requester_id is not None
            and proposal.requester_id == principal.user_id
        ):
            raise ForbiddenError(
                "Proposal requester cannot approve their own proposal.",
                code="self_approval_forbidden",
            )

        # Verify canonical payload hash against freshly recomputed DB state (INV-7 / T3).
        recomputed = _recompute_proposal_hash(proposal)
        if not hmac.compare_digest(recomputed.lower(), proposal.payload_hash.lower()):
            raise ConflictError(
                "Proposal state drifted from its canonical payload hash.",
                code="payload_hash_mismatch",
            )
        if not hmac.compare_digest(payload_hash.lower(), recomputed.lower()):
            raise ConflictError(
                "Submitted payload_hash does not match the current canonical proposal hash.",
                code="payload_hash_mismatch",
            )

        if decision is ProposalDecisionKind.APPROVED:
            if proposal.target_kind in PROPOSAL_REQUIRES_STAGING_TARGETS and (
                proposal.eval_passed is not True or not proposal.eval_gate_digest
            ):
                raise ConflictError(
                    "Proposal must pass staging evaluation gate before approval.",
                    code="staging_eval_gate_required",
                )
            await self._verify_proposal_provenance_live(proposal, principal=principal)

        await self._repo.add_decision(
            proposal_id=proposal.id,
            decision=decision,
            approval_scope=ProposalApprovalScope.HUMAN_REVIEW,
            decider_id=principal.user_id,
            policy_id=None,
            authorizing_admin_id=None,
            payload_hash=recomputed,
            reason=reason,
            expires_at=proposal.expires_at,
        )
        updated = await self._repo.update_proposal_status(proposal.id, status=target_status)
        assert updated is not None

        await self._audit.emit(
            action=AuditAction.KNOWLEDGE_PROPOSAL_DECIDED,
            actor=AuditActor.user(principal.user_id),
            resource_type="knowledge_proposal",
            resource_id=str(updated.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "proposal_id": str(updated.id),
                "decision": decision.value,
                "approval_scope": ProposalApprovalScope.HUMAN_REVIEW.value,
                "decider_id": str(principal.user_id),
                "payload_hash": recomputed,
            },
        )
        return updated

    @audited_resource("knowledge.proposal.promote", "knowledge_proposal", "proposal_id")
    async def promote_proposal(
        self,
        principal: Principal,
        proposal_id: UUID,
        *,
        payload_hash: str | None = None,
    ) -> PromotionResult:
        """Atomically consume single-use decision (human or auto_approve) and promote version."""
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        proposal = await self._repo.get_proposal(proposal_id, for_update=True)
        if proposal is None:
            raise NotFoundError("Knowledge proposal not found.")

        now = datetime.now(UTC)
        if now >= proposal.expires_at and proposal.status in (
            ProposalStatus.DRAFT,
            ProposalStatus.STAGED,
            ProposalStatus.PENDING_APPROVAL,
            ProposalStatus.APPROVED,
        ):
            await self._repo.update_proposal_status(
                proposal.id, status=ProposalStatus.EXPIRED, invalidation_reason="expired"
            )
            await self._session.commit()
            raise ConflictError("Knowledge proposal has expired.", code="proposal_expired")

        recomputed = _recompute_proposal_hash(proposal)
        if not hmac.compare_digest(recomputed.lower(), proposal.payload_hash.lower()):
            raise ConflictError(
                "Proposal was mutated after approval; canonical hash mismatch.",
                code="payload_hash_mismatch",
            )
        if payload_hash is not None and not hmac.compare_digest(
            payload_hash.lower(), recomputed.lower()
        ):
            raise ConflictError(
                "Submitted payload_hash does not match the current canonical proposal hash.",
                code="payload_hash_mismatch",
            )

        decision_entity = None
        approval_scope: ProposalApprovalScope

        if proposal.status is ProposalStatus.APPROVED:
            # Path A: Consume an existing single-use human approval.
            approved_decisions = [
                d
                for d in proposal.decisions
                if d.decision is ProposalDecisionKind.APPROVED and d.consumed_at is None
            ]
            if not approved_decisions:
                raise ConflictError(
                    "No unconsumed approval decision exists for this proposal.",
                    code="approval_already_consumed",
                )
            candidate = approved_decisions[-1]
            if not hmac.compare_digest(candidate.payload_hash.lower(), recomputed.lower()):
                raise ConflictError(
                    "Proposal payload was mutated after approval.",
                    code="payload_hash_mismatch",
                )
            if now >= candidate.expires_at:
                await self._repo.update_proposal_status(
                    proposal.id, status=ProposalStatus.EXPIRED, invalidation_reason="expired"
                )
                await self._session.commit()
                raise ConflictError("Approval decision has expired.", code="approval_expired")
            if (
                candidate.approval_scope is ProposalApprovalScope.HUMAN_REVIEW
                and candidate.decider_id is not None
                and proposal.requester_id is not None
                and candidate.decider_id == proposal.requester_id
            ):
                raise ForbiddenError(
                    "Self-approved proposals cannot be promoted.",
                    code="self_approval_forbidden",
                )

            await self._verify_proposal_provenance_live(proposal, principal=principal)

            consumed = await self._repo.consume_decision(
                decision_id=candidate.id,
                proposal_id=proposal.id,
                payload_hash=recomputed,
                now=now,
            )
            if consumed is None:
                raise ConflictError(
                    "Approval decision has already been consumed or expired.",
                    code="approval_already_consumed",
                )
            decision_entity = consumed
            approval_scope = consumed.approval_scope

        elif proposal.status in (ProposalStatus.STAGED, ProposalStatus.PENDING_APPROVAL):
            # Path B: Policy-governed auto_approve path (ADR-0046 §4.2).
            policy = await self._load_policy()
            eligible, denial_code = check_auto_approve_eligibility(
                proposal,
                policy,
                deployment_floor=self._deployment_min_posture,
            )
            if not eligible:
                if denial_code == "staging_eval_gate_required":
                    raise ConflictError(
                        "Proposal must pass staging evaluation gate before promotion.",
                        code=denial_code,
                    )
                raise ForbiddenError(
                    f"Auto-promotion denied ({denial_code}); explicit human approval is required.",
                    code=denial_code or "human_approval_required",
                )

            await self._verify_proposal_provenance_live(proposal, principal=principal)

            assert_valid_proposal_transition(proposal.status, ProposalStatus.APPROVED)
            decision_entity = await self._repo.add_decision(
                proposal_id=proposal.id,
                decision=ProposalDecisionKind.APPROVED,
                approval_scope=ProposalApprovalScope.TENANT_AUTO_APPROVE_POLICY,
                decider_id=None,
                policy_id=policy.id,
                authorizing_admin_id=policy.updated_by,
                payload_hash=recomputed,
                reason="Auto-approved under tenant knowledge_factory_policy",
                expires_at=proposal.expires_at,
                consumed_at=now,
            )
            approval_scope = ProposalApprovalScope.TENANT_AUTO_APPROVE_POLICY
            await self._audit.emit(
                action=AuditAction.KNOWLEDGE_PROPOSAL_DECIDED,
                actor=AuditActor.user(principal.user_id),
                resource_type="knowledge_proposal",
                resource_id=str(proposal.id),
                outcome=AuditOutcome.ALLOWED,
                request_id=self._request_id,
                source_ip=self._source_ip,
                metadata={
                    "proposal_id": str(proposal.id),
                    "decision": ProposalDecisionKind.APPROVED.value,
                    "approval_scope": approval_scope.value,
                    "policy_id": str(policy.id) if policy.id is not None else None,
                    "authorizing_admin_id": str(policy.updated_by)
                    if policy.updated_by is not None
                    else None,
                    "payload_hash": recomputed,
                },
            )
        else:
            try:
                assert_valid_proposal_transition(proposal.status, ProposalStatus.PROMOTED)
            except KnowledgeStateConflictError as exc:
                raise ConflictError(str(exc), code=exc.code) from exc
            raise ConflictError(
                f"Proposal in state '{proposal.status.value}' cannot be promoted.",
                code="invalid_proposal_transition",
            )

        adapter = self._adapters[proposal.target_kind]
        promoted_ref = await adapter.apply_promotion(
            self._repo,
            proposal=proposal,
            decision=decision_entity,
            actor_id=principal.user_id,
        )
        await self._repo.supersede_prior_promoted_proposals(
            target_kind=proposal.target_kind,
            target_id=proposal.target_id,
            exclude_proposal_id=proposal.id,
        )
        promoted_proposal = await self._repo.update_proposal_status(
            proposal.id,
            status=ProposalStatus.PROMOTED,
            promoted_version_id=promoted_ref.version.id,
            promoted_revision=promoted_ref.version.version,
        )
        assert promoted_proposal is not None

        await self._audit.emit(
            action=AuditAction.KNOWLEDGE_PROPOSAL_PROMOTED,
            actor=AuditActor.user(principal.user_id),
            resource_type="knowledge_proposal",
            resource_id=str(promoted_proposal.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "proposal_id": str(promoted_proposal.id),
                "target_kind": promoted_proposal.target_kind.value,
                "target_id": promoted_proposal.target_id,
                "promoted_revision": promoted_ref.version.version,
                "approval_scope": approval_scope.value,
                "payload_hash": recomputed,
            },
        )
        return PromotionResult(
            proposal=promoted_proposal,
            version=promoted_ref.version,
            approval_scope=approval_scope,
        )

    @audited_resource("knowledge.proposal.rollback", "knowledge_proposal", "proposal_id")
    async def rollback_proposal(
        self,
        principal: Principal,
        proposal_id: UUID,
        *,
        to_version: int | None = None,
        reason: str | None = None,
    ) -> RollbackResult:
        """One-click rollback of a promoted proposal to a prior immutable version."""
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        proposal = await self._repo.get_proposal(proposal_id, for_update=True)
        if proposal is None:
            raise NotFoundError("Knowledge proposal not found.")

        await self._assert_destination_role(
            principal,
            audience_scope=proposal.audience_scope,
            scope_ref=proposal.scope_ref,
            action_label="roll back knowledge proposals",
        )

        try:
            assert_valid_proposal_transition(proposal.status, ProposalStatus.ROLLED_BACK)
        except KnowledgeStateConflictError as exc:
            raise ConflictError(str(exc), code=exc.code) from exc

        active = await self._repo.get_active_version(
            target_kind=proposal.target_kind, target_id=proposal.target_id
        )
        if active is None:
            raise ConflictError("No active version exists to roll back.", code="no_active_version")

        target_ver = to_version if to_version is not None else active.version - 1
        if target_ver < 1 or target_ver == active.version:
            raise ConflictError(
                "No prior immutable version is available for rollback.",
                code="no_prior_version",
            )

        adapter = self._adapters[proposal.target_kind]
        try:
            rolled = await adapter.apply_rollback(
                self._repo,
                target_id=proposal.target_id,
                from_version=active.version,
                to_version=target_ver,
                actor_id=principal.user_id,
            )
        except LookupError as exc:
            raise NotFoundError(str(exc)) from exc

        await self._repo.update_proposal_status(proposal.id, status=ProposalStatus.ROLLED_BACK)
        await self._audit.emit(
            action=AuditAction.KNOWLEDGE_PROPOSAL_ROLLED_BACK,
            actor=AuditActor.user(principal.user_id),
            resource_type="knowledge_proposal",
            resource_id=str(proposal.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "target_kind": proposal.target_kind.value,
                "target_id": proposal.target_id,
                "from_revision": active.version,
                "to_revision": target_ver,
                "approval_scope": ProposalApprovalScope.HUMAN_REVIEW.value,
                **({"reason": reason} if reason else {}),
            },
        )
        return RollbackResult(
            target_kind=proposal.target_kind,
            target_id=proposal.target_id,
            from_version=active.version,
            to_version=target_ver,
            version=rolled.version,
        )

    # --- Versions & Tenant Skills --------------------------------------------

    async def list_versions(
        self,
        principal: Principal,
        *,
        target_kind: ProposalTargetKind | None = None,
        target_id: str | None = None,
        limit: int = 50,
    ) -> list[KnowledgeVersionEntity]:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        return await self._repo.list_versions(
            target_kind=target_kind, target_id=target_id, limit=limit
        )

    async def list_tenant_skills(self, principal: Principal) -> list[TenantSkillDetailResult]:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        skill_ids = await self._repo.list_skill_ids()
        results: list[TenantSkillDetailResult] = []
        for skill_id in skill_ids:
            pointers = tuple(await self._repo.list_skill_pointers(skill_id))
            versions = tuple(await self._repo.list_skill_versions(skill_id))
            results.append(
                TenantSkillDetailResult(skill_id=skill_id, pointers=pointers, versions=versions)
            )
        return results

    @audited_resource("knowledge.skill.read", "tenant_skill", "skill_id")
    async def get_tenant_skill(
        self, principal: Principal, skill_id: str
    ) -> TenantSkillDetailResult:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        versions = tuple(await self._repo.list_skill_versions(skill_id))
        if not versions:
            raise NotFoundError("Tenant skill not found.")
        pointers = tuple(await self._repo.list_skill_pointers(skill_id))
        return TenantSkillDetailResult(skill_id=skill_id, pointers=pointers, versions=versions)

    @audited_resource("knowledge.skill.versions.read", "tenant_skill", "skill_id")
    async def list_tenant_skill_versions(
        self, principal: Principal, skill_id: str
    ) -> list[TenantSkillVersionEntity]:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        versions = await self._repo.list_skill_versions(skill_id)
        if not versions:
            raise NotFoundError("Tenant skill not found.")
        return versions

    @audited_resource("knowledge.skill.rollback", "tenant_skill", "skill_id")
    async def rollback_tenant_skill(
        self,
        principal: Principal,
        skill_id: str,
        *,
        to_version: int,
        reason: str | None = None,
    ) -> RollbackResult:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        versions = await self._repo.list_skill_versions(skill_id)
        if not versions:
            raise NotFoundError("Tenant skill not found.")
        latest = versions[0]
        await self._assert_destination_role(
            principal,
            audience_scope=latest.audience_scope,
            scope_ref=latest.scope_ref,
            action_label="roll back tenant skills",
        )

        active = await self._repo.get_active_version(
            target_kind=ProposalTargetKind.TENANT_SKILL, target_id=skill_id
        )
        if active is None:
            raise ConflictError("Tenant skill has no active version.", code="no_active_version")
        if to_version == active.version:
            raise ConflictError(
                f"Tenant skill '{skill_id}' is already at version {to_version}.",
                code="already_at_target_version",
            )

        adapter = self._adapters[ProposalTargetKind.TENANT_SKILL]
        try:
            rolled = await adapter.apply_rollback(
                self._repo,
                target_id=skill_id,
                from_version=active.version,
                to_version=to_version,
                actor_id=principal.user_id,
            )
        except LookupError as exc:
            raise NotFoundError(str(exc)) from exc

        await self._audit.emit(
            action=AuditAction.KNOWLEDGE_PROPOSAL_ROLLED_BACK,
            actor=AuditActor.user(principal.user_id),
            resource_type="tenant_skill",
            resource_id=skill_id,
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "target_kind": ProposalTargetKind.TENANT_SKILL.value,
                "target_id": skill_id,
                "from_revision": active.version,
                "to_revision": to_version,
                "approval_scope": ProposalApprovalScope.HUMAN_REVIEW.value,
                **({"reason": reason} if reason else {}),
            },
        )
        return RollbackResult(
            target_kind=ProposalTargetKind.TENANT_SKILL,
            target_id=skill_id,
            from_version=active.version,
            to_version=to_version,
            version=rolled.version,
        )

    # --- Revocation Hook -----------------------------------------------------

    async def revoke_root(
        self,
        *,
        root_kind: ResourceRefKind,
        root_id: str,
        actor: AuditActor | None = None,
        reason: str = "root_revoked",
    ) -> RevocationImpact:
        return await propagate_root_revocation(
            self._session,
            tenant_id=self._tenant_id,
            root_kind=root_kind,
            root_id=root_id,
            audit=self._audit,
            actor=actor or AuditActor.system(),
            request_id=self._request_id,
            source_ip=self._source_ip if actor is not None else "system",
            reason=reason,
        )
