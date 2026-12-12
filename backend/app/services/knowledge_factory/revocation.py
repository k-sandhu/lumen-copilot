"""Revocation and purge propagation hook for Knowledge Factory (INV-2 / ADR-0046 §4.4).

When a document, collection grant, source, or DB view is deleted, narrowed, or
revoked, calling :func:`propagate_root_revocation` inside the tenant transaction:
1. Marks matching ``knowledge_proposal_provenance`` rows revoked and transitions
   all open proposals citing that root to ``invalidated``, emitting
   ``knowledge.proposal.invalidated`` (INV-6).
2. Flags live ``knowledge_versions`` as ``stale_provenance=True`` (and sets
   ``withheld=True`` for Knowledge/Process Hubs).
3. Marks impacted ``tenant_skill_pointers`` as ``stale_provenance=True`` (and
   disables them when the tenant policy sets ``disable_skill_on_root_revocation``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.knowledge_factory import KnowledgeFactoryRepository
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AuditOutcome
from app.domain.knowledge_factory import ResourceRefKind
from app.services.audit import AuditSink


@dataclass(frozen=True, slots=True)
class RevocationImpact:
    invalidated_proposal_ids: tuple[UUID, ...]
    affected_live_versions: int
    affected_skill_pointers: int


async def propagate_root_revocation(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    root_kind: ResourceRefKind,
    root_id: str,
    audit: AuditSink,
    actor: AuditActor,
    request_id: str,
    source_ip: str = "system",
    reason: str = "root_revoked",
) -> RevocationImpact:
    """Propagate root revocation/deletion across open proposals and live versions."""
    repo = KnowledgeFactoryRepository(session, tenant_id)
    now = datetime.now(UTC)
    policy = await repo.get_policy()
    disable_skills = policy.disable_skill_on_root_revocation if policy is not None else False

    invalidated_ids = await repo.invalidate_open_proposals_for_root(
        root_kind=root_kind,
        root_id=root_id,
        reason=reason,
        now=now,
    )
    for proposal_id in invalidated_ids:
        await audit.emit(
            action=AuditAction.KNOWLEDGE_PROPOSAL_INVALIDATED,
            actor=actor,
            resource_type="knowledge_proposal",
            resource_id=str(proposal_id),
            outcome=AuditOutcome.ALLOWED,
            request_id=request_id,
            source_ip=source_ip,
            metadata={
                "proposal_id": str(proposal_id),
                "reason": reason,
                "affected_root_count": 1,
                "root_kind": root_kind.value,
                "root_id": root_id,
            },
        )

    affected_versions, affected_pointers = await repo.mark_live_versions_for_revoked_root(
        root_kind=root_kind,
        root_id=root_id,
        disable_skills=disable_skills,
    )
    return RevocationImpact(
        invalidated_proposal_ids=tuple(invalidated_ids),
        affected_live_versions=affected_versions,
        affected_skill_pointers=affected_pointers,
    )
