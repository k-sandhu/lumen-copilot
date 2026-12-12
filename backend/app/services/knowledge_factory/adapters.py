"""Pluggable Target Adapter protocol and default implementations (ADR-0046 §6, #1099).

Knowledge Factory interacts with downstream knowledge surfaces (Tenant Skills,
SQL Catalog, Knowledge Hubs, Process Hubs, Org Memory) solely through
:class:`KnowledgeTargetAdapter`.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from app.db.knowledge_factory import KnowledgeFactoryRepository
from app.domain.knowledge_factory import (
    AudienceScope,
    KnowledgeProposalDecisionEntity,
    KnowledgeProposalEntity,
    KnowledgeVersionEntity,
    ProposalTargetKind,
    ProvenanceRoot,
    SkillEnv,
    compute_eval_gate_digest,
    validate_tenant_skill_payload,
)
from app.services.skills.catalog import load_releases


@dataclass(frozen=True, slots=True)
class ValidationResult:
    ok: bool
    normalized_diff: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class EvalGateResult:
    passed: bool
    digest: str
    summary: str


@dataclass(frozen=True, slots=True)
class PromotedRevisionRef:
    version: KnowledgeVersionEntity


class KnowledgeTargetAdapter(Protocol):
    """Typed seam between Knowledge Factory promotion and a target surface."""

    target_kind: ProposalTargetKind

    def validate_diff(
        self,
        *,
        target_id: str,
        exact_diff: Mapping[str, Any],
        provenance_roots: Sequence[ProvenanceRoot],
    ) -> ValidationResult: ...

    def run_staging_gate(
        self,
        *,
        proposal: KnowledgeProposalEntity,
        eval_passed: bool,
        eval_summary: str | None,
    ) -> EvalGateResult: ...

    async def apply_promotion(
        self,
        repo: KnowledgeFactoryRepository,
        *,
        proposal: KnowledgeProposalEntity,
        decision: KnowledgeProposalDecisionEntity,
        actor_id: UUID | None,
    ) -> PromotedRevisionRef: ...

    async def apply_rollback(
        self,
        repo: KnowledgeFactoryRepository,
        *,
        target_id: str,
        from_version: int,
        to_version: int,
        actor_id: UUID | None,
    ) -> PromotedRevisionRef: ...


class DefaultVersionedTargetAdapter:
    """Default adapter persisting immutable snapshots in ``knowledge_versions``."""

    def __init__(self, target_kind: ProposalTargetKind) -> None:
        self.target_kind = target_kind

    def validate_diff(
        self,
        *,
        target_id: str,
        exact_diff: Mapping[str, Any],
        provenance_roots: Sequence[ProvenanceRoot],
    ) -> ValidationResult:
        _ = (target_id, provenance_roots)
        return ValidationResult(ok=True, normalized_diff=dict(exact_diff))

    def run_staging_gate(
        self,
        *,
        proposal: KnowledgeProposalEntity,
        eval_passed: bool,
        eval_summary: str | None,
    ) -> EvalGateResult:
        default_msg = "Staging checks passed." if eval_passed else "Staging checks failed."
        summary = (eval_summary or default_msg).strip()
        digest = compute_eval_gate_digest(
            target_kind=proposal.target_kind,
            target_id=proposal.target_id,
            exact_diff=proposal.exact_diff,
            provenance_roots=proposal.provenance_roots,
            eval_passed=eval_passed,
            eval_summary=summary,
        )
        return EvalGateResult(passed=eval_passed, digest=digest, summary=summary)

    async def apply_promotion(
        self,
        repo: KnowledgeFactoryRepository,
        *,
        proposal: KnowledgeProposalEntity,
        decision: KnowledgeProposalDecisionEntity,
        actor_id: UUID | None,
    ) -> PromotedRevisionRef:
        _ = decision
        version = await repo.create_active_version(
            target_kind=proposal.target_kind,
            target_id=proposal.target_id,
            audience_scope=proposal.audience_scope,
            scope_ref=proposal.scope_ref,
            payload=proposal.exact_diff,
            payload_hash=proposal.payload_hash,
            provenance_roots=proposal.provenance_roots,
            proposal_id=proposal.id,
            created_by=actor_id,
        )
        return PromotedRevisionRef(version=version)

    async def apply_rollback(
        self,
        repo: KnowledgeFactoryRepository,
        *,
        target_id: str,
        from_version: int,
        to_version: int,
        actor_id: UUID | None,
    ) -> PromotedRevisionRef:
        _ = actor_id
        version = await repo.activate_version(
            target_kind=self.target_kind,
            target_id=target_id,
            to_version=to_version,
            rolled_back_from=from_version,
        )
        if version is None:
            raise LookupError(f"Target version {to_version} not found for {target_id}.")
        return PromotedRevisionRef(version=version)


class TenantSkillTargetAdapter(DefaultVersionedTargetAdapter):
    """Adapter for ``tenant_skill`` enforcing ADR-0046 §5.2 non-escalation and pointers."""

    def __init__(self, *, reserved_builtin_ids: Collection[str] | None = None) -> None:
        super().__init__(ProposalTargetKind.TENANT_SKILL)
        self._reserved_builtin_ids: frozenset[str] = (
            frozenset(reserved_builtin_ids)
            if reserved_builtin_ids is not None
            else frozenset(release.id for release in load_releases())
        )

    def validate_diff(
        self,
        *,
        target_id: str,
        exact_diff: Mapping[str, Any],
        provenance_roots: Sequence[ProvenanceRoot],
    ) -> ValidationResult:
        _ = provenance_roots
        normalized = validate_tenant_skill_payload(
            target_id,
            exact_diff,
            reserved_builtin_ids=self._reserved_builtin_ids,
        )
        return ValidationResult(ok=True, normalized_diff=normalized)

    def run_staging_gate(
        self,
        *,
        proposal: KnowledgeProposalEntity,
        eval_passed: bool,
        eval_summary: str | None,
    ) -> EvalGateResult:
        # Re-run structural non-escalation validator on staging before computing digest.
        validate_tenant_skill_payload(
            proposal.target_id,
            proposal.exact_diff,
            reserved_builtin_ids=self._reserved_builtin_ids,
        )
        return super().run_staging_gate(
            proposal=proposal, eval_passed=eval_passed, eval_summary=eval_summary
        )

    async def apply_promotion(
        self,
        repo: KnowledgeFactoryRepository,
        *,
        proposal: KnowledgeProposalEntity,
        decision: KnowledgeProposalDecisionEntity,
        actor_id: UUID | None,
    ) -> PromotedRevisionRef:
        ref = await super().apply_promotion(
            repo, proposal=proposal, decision=decision, actor_id=actor_id
        )
        await repo.upsert_skill_version_and_pointer(
            skill_id=proposal.target_id,
            version=ref.version.version,
            env=SkillEnv.ACTIVE,
            audience_scope=proposal.audience_scope,
            scope_ref=proposal.scope_ref,
            payload=proposal.exact_diff,
            provenance_roots=proposal.provenance_roots,
            proposal_id=proposal.id,
            actor_id=actor_id,
        )
        return ref

    async def apply_rollback(
        self,
        repo: KnowledgeFactoryRepository,
        *,
        target_id: str,
        from_version: int,
        to_version: int,
        actor_id: UUID | None,
    ) -> PromotedRevisionRef:
        ref = await super().apply_rollback(
            repo,
            target_id=target_id,
            from_version=from_version,
            to_version=to_version,
            actor_id=actor_id,
        )
        await repo.set_skill_pointer(
            skill_id=target_id,
            env=SkillEnv.ACTIVE,
            version=to_version,
            proposal_id=ref.version.proposal_id,
            updated_by=actor_id,
            stale_provenance=ref.version.stale_provenance,
            disabled=False,
        )
        return ref


def default_adapter_registry() -> dict[ProposalTargetKind, KnowledgeTargetAdapter]:
    """Build the default pluggable adapter map for all supported target kinds."""
    return {
        ProposalTargetKind.TENANT_SKILL: TenantSkillTargetAdapter(),
        ProposalTargetKind.SQL_CATALOG_ENTRY: DefaultVersionedTargetAdapter(
            ProposalTargetKind.SQL_CATALOG_ENTRY
        ),
        ProposalTargetKind.KNOWLEDGE_HUB: DefaultVersionedTargetAdapter(
            ProposalTargetKind.KNOWLEDGE_HUB
        ),
        ProposalTargetKind.PROCESS_HUB: DefaultVersionedTargetAdapter(
            ProposalTargetKind.PROCESS_HUB
        ),
        ProposalTargetKind.ORG_MEMORY: DefaultVersionedTargetAdapter(ProposalTargetKind.ORG_MEMORY),
    }


def scope_allows_read(
    *,
    scope: AudienceScope,
    owner_user_id: UUID | None,
    viewer_user_id: UUID,
    is_admin: bool,
    granted_collection_ids: frozenset[UUID],
    collection_scope_id: UUID | None = None,
) -> bool:
    """Audience privacy firewall predicate for reading detailed rows (ADR-0046 §2.2)."""
    if scope is AudienceScope.PERSONAL:
        return owner_user_id is not None and owner_user_id == viewer_user_id
    if scope is AudienceScope.COLLECTION:
        if is_admin:
            return True
        if owner_user_id is not None and owner_user_id == viewer_user_id:
            return True
        return collection_scope_id is not None and collection_scope_id in granted_collection_ids
    # Space / org signals are visible within the tenant (space-level ACL refinement lands later).
    return True
