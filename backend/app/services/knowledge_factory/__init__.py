"""Knowledge Factory service package (ADR-0046, #1099)."""

from app.services.knowledge_factory.adapters import (
    DefaultVersionedTargetAdapter,
    EvalGateResult,
    KnowledgeTargetAdapter,
    PromotedRevisionRef,
    TenantSkillTargetAdapter,
    ValidationResult,
    default_adapter_registry,
)
from app.services.knowledge_factory.revocation import RevocationImpact, propagate_root_revocation
from app.services.knowledge_factory.service import (
    KnowledgeFactoryService,
    PolicyView,
    PromotionResult,
    RollbackResult,
    TenantSkillDetailResult,
)

__all__ = [
    "DefaultVersionedTargetAdapter",
    "EvalGateResult",
    "KnowledgeFactoryService",
    "KnowledgeTargetAdapter",
    "PolicyView",
    "PromotedRevisionRef",
    "PromotionResult",
    "RevocationImpact",
    "RollbackResult",
    "TenantSkillDetailResult",
    "TenantSkillTargetAdapter",
    "ValidationResult",
    "default_adapter_registry",
    "propagate_root_revocation",
]
