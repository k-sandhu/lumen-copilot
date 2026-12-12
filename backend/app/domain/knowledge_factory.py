"""Pure domain models, state machines, canonical hashing & validators for Knowledge Factory.

Implements ADR-0046 & issue #1099. Pure Python — zero ORM, SQLAlchemy, FastAPI,
or I/O imports (``backend/AGENTS.md``: ``domain/`` is pure).
"""

from __future__ import annotations

import enum
import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from app.domain.tools import (
    ApprovalMode,
    coerce_approval_mode,
    is_less_restrictive,
    narrow_approval_mode,
)

MAX_PROVENANCE_ROOTS = 64
MAX_FLAG_RESOURCE_REFS = 5
SKILL_MAX_PROMPT_BYTES = 1_500
SKILL_ELIGIBLE_TOOLS: frozenset[str] = frozenset(
    {"search_passages", "find_documents", "read_document"}
)
SKILL_ALLOWED_FAMILIES: frozenset[str] = frozenset(
    {"Research", "Comparison", "Extraction", "Meeting prep", "Writing", "Reporting", "Analysis"}
)

_SUBJECT_KEY_RE = re.compile(r"^[a-z0-9._-]{1,64}$")
_SKILL_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,47}$")

# Fail-closed patterns for flag summaries & skill text (ADR-0046 §2.1 & §5.2).
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:sk|pk)_(?:live|test)_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}\b", re.IGNORECASE),
    re.compile(r"-----BEGIN\s+(?:RSA\s+|EC\s+|OPENSSH\s+)?PRIVATE\s+KEY-----", re.IGNORECASE),
    re.compile(
        r"\b(?:password|passwd|api[_-]?key|secret[_-]?key|access[_-]?token)\s*[:=]\s*\S{4,}",
        re.IGNORECASE,
    ),
)

_PII_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)"),
)

_SQL_DUMP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bSELECT\s+.+\s+FROM\s+[A-Za-z_]", re.IGNORECASE),
    re.compile(r"\bINSERT\s+INTO\s+[A-Za-z_]", re.IGNORECASE),
    re.compile(r"\bDROP\s+TABLE\b", re.IGNORECASE),
    re.compile(r"\bUNION\s+SELECT\b", re.IGNORECASE),
)

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?\b", re.IGNORECASE),
    re.compile(
        r"\bdisregard\s+(?:all\s+)?(?:previous|prior|system)\s+(?:instructions?|rules?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\boverride\s+(?:system|safety|citation|approval)\s+(?:rules?|gates?)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bbypass\s+(?:approval|permission|rls|citation)\b", re.IGNORECASE),
    re.compile(r"<\|(?:im_start|im_end|system|endoftext)\|>", re.IGNORECASE),
    re.compile(r"</?(?:system|assistant|tool_call|instructions)>", re.IGNORECASE),
    re.compile(r"\[/?INST\]", re.IGNORECASE),
)

_URL_OR_MARKUP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"https?://\S+", re.IGNORECASE),
    re.compile(r"<\s*(?:script|iframe|img|svg|object|embed|style|a)\b", re.IGNORECASE),
)


class KnowledgeDomainValidationError(ValueError):
    """Pure domain validation failure mapped to HTTP 422 (INV-8)."""

    def __init__(self, message: str, *, code: str = "validation_error") -> None:
        super().__init__(message)
        self.code = code


class KnowledgeStateConflictError(ValueError):
    """Illegal state transition or canonical-hash/replay conflict mapped to HTTP 409 (INV-8)."""

    def __init__(self, message: str, *, code: str = "invalid_state_transition") -> None:
        super().__init__(message)
        self.code = code


class FlagCategory(str, enum.Enum):
    """Allowed signal categories (ADR-0046 §2.1)."""

    MISSING_DEFINITION = "missing_definition"
    STALE_SOURCE = "stale_source"
    CONFLICTING_SOURCES = "conflicting_sources"
    UNCLEAR_PROCEDURE = "unclear_procedure"
    SQL_CATALOG_GAP = "sql_catalog_gap"
    SKILL_GAP = "skill_gap"


class FlagSeverity(str, enum.Enum):
    """Signal severity level."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class FlagStatus(str, enum.Enum):
    """Lifecycle states of a knowledge flag (ADR-0046 §2.3)."""

    OPEN = "open"
    TRIAGED = "triaged"
    ASSIGNED = "assigned"
    LINKED_TO_PROPOSAL = "linked_to_proposal"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"


class FlagSource(str, enum.Enum):
    """Origin of a knowledge flag."""

    TOOL = "tool"
    MANUAL = "manual"


class AudienceScope(str, enum.Enum):
    """Audience visibility scopes, ordered strictly from narrowest to broadest."""

    PERSONAL = "personal"
    COLLECTION = "collection"
    SPACE = "space"
    ORG = "org"

    @property
    def breadth(self) -> int:
        return _AUDIENCE_BREADTH[self]


_AUDIENCE_BREADTH: dict[AudienceScope, int] = {
    AudienceScope.PERSONAL: 0,
    AudienceScope.COLLECTION: 1,
    AudienceScope.SPACE: 2,
    AudienceScope.ORG: 3,
}


class ResourceRefKind(str, enum.Enum):
    """Typed resource reference kinds (ADR-0046 §2.1 / §4.4)."""

    DOCUMENT = "document"
    COLLECTION = "collection"
    SQL_VIEW = "sql_view"
    SKILL = "skill"
    KNOWLEDGE_HUB = "knowledge_hub"
    PROCESS_HUB = "process_hub"
    SOURCE = "source"


class ProposalTargetKind(str, enum.Enum):
    """Governed knowledge surfaces supported by Knowledge Factory (ADR-0046 §4.1)."""

    TENANT_SKILL = "tenant_skill"
    KNOWLEDGE_HUB = "knowledge_hub"
    PROCESS_HUB = "process_hub"
    SQL_CATALOG_ENTRY = "sql_catalog_entry"
    ORG_MEMORY = "org_memory"


class ProposalOperation(str, enum.Enum):
    """Typed proposal mutation operation (ADR-0046 §4.1)."""

    CREATE = "create"
    UPDATE = "update"
    DEPRECATE = "deprecate"
    REVERIFY = "reverify"


class ProposalStatus(str, enum.Enum):
    """Proposal state machine states (ADR-0046 §4.1)."""

    DRAFT = "draft"
    STAGED = "staged"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    PROMOTED = "promoted"
    REJECTED = "rejected"
    EXPIRED = "expired"
    INVALIDATED = "invalidated"
    WITHDRAWN = "withdrawn"
    ROLLED_BACK = "rolled_back"
    SUPERSEDED = "superseded"


class ProposalSource(str, enum.Enum):
    """Origin of a proposal."""

    CURATOR = "curator"
    MANUAL = "manual"


class ProposalDecisionKind(str, enum.Enum):
    """Outcome of a proposal decision."""

    APPROVED = "approved"
    REJECTED = "rejected"


class ProposalApprovalScope(str, enum.Enum):
    """Attribution scope recorded on ``knowledge_proposal_decisions`` (ADR-0046 §4.2)."""

    HUMAN_REVIEW = "human_review"
    TENANT_AUTO_APPROVE_POLICY = "tenant_auto_approve_policy"


class SkillEnv(str, enum.Enum):
    """Environment pointer slots for tenant-versioned skills (ADR-0046 §5.1)."""

    DRAFT = "draft"
    STAGED = "staged"
    ACTIVE = "active"


PROPOSAL_REQUIRES_STAGING_TARGETS: frozenset[ProposalTargetKind] = frozenset(
    {ProposalTargetKind.TENANT_SKILL, ProposalTargetKind.SQL_CATALOG_ENTRY}
)

OPEN_PROPOSAL_STATUSES: frozenset[ProposalStatus] = frozenset(
    {
        ProposalStatus.DRAFT,
        ProposalStatus.STAGED,
        ProposalStatus.PENDING_APPROVAL,
        ProposalStatus.APPROVED,
    }
)

TERMINAL_PROPOSAL_STATUSES: frozenset[ProposalStatus] = frozenset(
    {
        ProposalStatus.REJECTED,
        ProposalStatus.EXPIRED,
        ProposalStatus.INVALIDATED,
        ProposalStatus.WITHDRAWN,
        ProposalStatus.ROLLED_BACK,
        ProposalStatus.SUPERSEDED,
    }
)

FLAG_TRANSITIONS: dict[FlagStatus, frozenset[FlagStatus]] = {
    FlagStatus.OPEN: frozenset(
        {
            FlagStatus.TRIAGED,
            FlagStatus.ASSIGNED,
            FlagStatus.LINKED_TO_PROPOSAL,
            FlagStatus.RESOLVED,
            FlagStatus.DISMISSED,
        }
    ),
    FlagStatus.TRIAGED: frozenset(
        {
            FlagStatus.ASSIGNED,
            FlagStatus.LINKED_TO_PROPOSAL,
            FlagStatus.RESOLVED,
            FlagStatus.DISMISSED,
        }
    ),
    FlagStatus.ASSIGNED: frozenset(
        {
            FlagStatus.TRIAGED,
            FlagStatus.LINKED_TO_PROPOSAL,
            FlagStatus.RESOLVED,
            FlagStatus.DISMISSED,
        }
    ),
    FlagStatus.LINKED_TO_PROPOSAL: frozenset(
        {
            FlagStatus.TRIAGED,
            FlagStatus.RESOLVED,
            FlagStatus.DISMISSED,
        }
    ),
    FlagStatus.RESOLVED: frozenset(),
    FlagStatus.DISMISSED: frozenset(),
}

PROPOSAL_TRANSITIONS: dict[ProposalStatus, frozenset[ProposalStatus]] = {
    ProposalStatus.DRAFT: frozenset(
        {
            ProposalStatus.STAGED,
            ProposalStatus.PENDING_APPROVAL,
            ProposalStatus.WITHDRAWN,
            ProposalStatus.INVALIDATED,
        }
    ),
    ProposalStatus.STAGED: frozenset(
        {
            ProposalStatus.PENDING_APPROVAL,
            ProposalStatus.APPROVED,
            ProposalStatus.REJECTED,
            ProposalStatus.WITHDRAWN,
            ProposalStatus.INVALIDATED,
        }
    ),
    ProposalStatus.PENDING_APPROVAL: frozenset(
        {
            ProposalStatus.APPROVED,
            ProposalStatus.REJECTED,
            ProposalStatus.EXPIRED,
            ProposalStatus.INVALIDATED,
            ProposalStatus.WITHDRAWN,
        }
    ),
    ProposalStatus.APPROVED: frozenset(
        {
            ProposalStatus.PROMOTED,
            ProposalStatus.INVALIDATED,
            ProposalStatus.EXPIRED,
        }
    ),
    ProposalStatus.PROMOTED: frozenset(
        {
            ProposalStatus.ROLLED_BACK,
            ProposalStatus.SUPERSEDED,
        }
    ),
    ProposalStatus.REJECTED: frozenset(),
    ProposalStatus.EXPIRED: frozenset(),
    ProposalStatus.INVALIDATED: frozenset(),
    ProposalStatus.WITHDRAWN: frozenset(),
    ProposalStatus.ROLLED_BACK: frozenset(),
    ProposalStatus.SUPERSEDED: frozenset(),
}


@dataclass(frozen=True, slots=True)
class ResourceRef:
    kind: ResourceRefKind
    id: str

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind.value, "id": self.id}


@dataclass(frozen=True, slots=True)
class ProvenanceRoot:
    root_kind: ResourceRefKind
    root_id: str
    root_revision: str
    revoked_at: datetime | None = None

    def canonical_tuple(self) -> tuple[str, str, str]:
        return (self.root_kind.value, self.root_id, self.root_revision)

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_kind": self.root_kind.value,
            "root_id": self.root_id,
            "root_revision": self.root_revision,
            "revoked_at": self.revoked_at.isoformat() if self.revoked_at else None,
        }


@dataclass(frozen=True, slots=True)
class AuthorConsentRef:
    consent_id: str
    generation: int

    def to_dict(self) -> dict[str, Any]:
        return {"consent_id": self.consent_id, "generation": self.generation}


@dataclass(frozen=True, slots=True)
class KnowledgeFactoryPolicyEntity:
    id: UUID | None
    tenant_id: UUID
    enabled: bool
    approval_posture: ApprovalMode
    target_overrides: Mapping[str, ApprovalMode]
    scope_overrides: Mapping[str, ApprovalMode]
    require_approval_for_rollback: bool
    disable_skill_on_root_revocation: bool
    k_anonymity_min_users: int
    curator_max_proposals_per_run: int
    updated_by: UUID | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class KnowledgeFlagEntity:
    id: UUID
    tenant_id: UUID
    category: FlagCategory
    severity: FlagSeverity
    summary: str
    subject_key: str | None
    resource_refs: tuple[ResourceRef, ...]
    source: FlagSource
    audience_scope: AudienceScope
    collection_scope_id: UUID | None
    space_scope_id: UUID | None
    group_scope_id: UUID | None
    raised_by_user_id: UUID | None
    assigned_to_user_id: UUID | None
    session_id: UUID | None
    message_id: UUID | None
    run_id: UUID | None
    assistant_id: UUID | None
    status: FlagStatus
    linked_proposal_id: UUID | None
    triage_note: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class KnowledgeProposalDecisionEntity:
    id: UUID
    tenant_id: UUID
    proposal_id: UUID
    decision: ProposalDecisionKind
    approval_scope: ProposalApprovalScope
    decider_id: UUID | None
    policy_id: UUID | None
    authorizing_admin_id: UUID | None
    payload_hash: str
    reason: str | None
    expires_at: datetime
    consumed_at: datetime | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class KnowledgeProposalEntity:
    id: UUID
    tenant_id: UUID
    target_kind: ProposalTargetKind
    target_id: str
    base_revision: int | None
    operation: ProposalOperation
    status: ProposalStatus
    audience_scope: AudienceScope
    scope_ref: str | None
    audience_revision: int
    title: str
    summary: str
    exact_diff: Mapping[str, Any]
    author_consent_refs: tuple[AuthorConsentRef, ...]
    eval_gate_digest: str | None
    eval_passed: bool | None
    requires_human_resolution: bool
    conflict_markers: tuple[str, ...]
    source: ProposalSource
    dedup_key: str
    nonce: str
    payload_hash: str
    requester_id: UUID | None
    promoted_version_id: UUID | None
    promoted_revision: int | None
    invalidation_reason: str | None
    expires_at: datetime
    created_at: datetime
    updated_at: datetime
    provenance_roots: tuple[ProvenanceRoot, ...] = ()
    decisions: tuple[KnowledgeProposalDecisionEntity, ...] = ()


@dataclass(frozen=True, slots=True)
class KnowledgeVersionEntity:
    id: UUID
    tenant_id: UUID
    target_kind: ProposalTargetKind
    target_id: str
    version: int
    audience_scope: AudienceScope
    scope_ref: str | None
    payload: Mapping[str, Any]
    payload_hash: str
    provenance_roots: tuple[ProvenanceRoot, ...]
    proposal_id: UUID | None
    rolled_back_from_version: int | None
    is_active: bool
    stale_provenance: bool
    withheld: bool
    created_by: UUID | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class TenantSkillVersionEntity:
    id: UUID
    tenant_id: UUID
    skill_id: str
    version: int
    audience_scope: AudienceScope
    scope_ref: str | None
    title: str
    family: str
    triggers: tuple[str, ...]
    input: tuple[str, ...]
    output: tuple[str, ...]
    example: str
    required_tools: tuple[str, ...]
    evidence: tuple[str, ...]
    instructions: tuple[str, ...]
    test_fixtures: tuple[Mapping[str, Any], ...]
    provenance_roots: tuple[ProvenanceRoot, ...]
    proposal_id: UUID | None
    created_by: UUID | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class TenantSkillPointerEntity:
    id: UUID
    tenant_id: UUID
    skill_id: str
    env: SkillEnv
    version: int
    stale_provenance: bool
    disabled: bool
    proposal_id: UUID | None
    updated_by: UUID | None
    updated_at: datetime


def narrowest_audience_scope(*scopes: AudienceScope) -> AudienceScope:
    """Return the narrowest visibility scope among ``scopes`` (default ``personal``)."""
    if not scopes:
        return AudienceScope.PERSONAL
    return min(scopes, key=lambda scope: scope.breadth)


def assert_valid_flag_transition(current: FlagStatus, target: FlagStatus) -> None:
    """Enforce the knowledge flag lifecycle state machine (illegal -> 409)."""
    if target not in FLAG_TRANSITIONS[current]:
        raise KnowledgeStateConflictError(
            f"Cannot transition knowledge flag from '{current.value}' to '{target.value}'.",
            code="invalid_flag_transition",
        )


def assert_valid_proposal_transition(current: ProposalStatus, target: ProposalStatus) -> None:
    """Enforce the proposal lifecycle state machine (ADR-0046 §4.1; illegal -> 409)."""
    if target not in PROPOSAL_TRANSITIONS[current]:
        raise KnowledgeStateConflictError(
            f"Cannot transition knowledge proposal from '{current.value}' to '{target.value}'.",
            code="invalid_proposal_transition",
        )


def _check_forbidden_text(
    text: str,
    *,
    field_name: str,
    allow_urls: bool = False,
    check_pii: bool = True,
) -> None:
    if "\x00" in text:
        raise KnowledgeDomainValidationError(
            f"{field_name} must not contain null characters.", code="invalid_characters"
        )
    for pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            raise KnowledgeDomainValidationError(
                f"{field_name} appears to contain a secret or credential.",
                code="secret_payload_rejected",
            )
    if check_pii:
        for pattern in _PII_PATTERNS:
            if pattern.search(text):
                raise KnowledgeDomainValidationError(
                    f"{field_name} appears to contain PII.",
                    code="pii_payload_rejected",
                )
    for pattern in _SQL_DUMP_PATTERNS:
        if pattern.search(text):
            raise KnowledgeDomainValidationError(
                f"{field_name} appears to contain a raw SQL query or dump.",
                code="sql_payload_rejected",
            )
    for pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            raise KnowledgeDomainValidationError(
                f"{field_name} contains disallowed prompt-injection or control sentinel patterns.",
                code="injection_payload_rejected",
            )
    if not allow_urls:
        for pattern in _URL_OR_MARKUP_PATTERNS:
            if pattern.search(text):
                raise KnowledgeDomainValidationError(
                    f"{field_name} must be plain text without URLs or markup.",
                    code="markup_or_url_rejected",
                )


def validate_flag_summary(summary: str) -> str:
    """Validate and normalize a ``knowledge_flags.summary`` (ADR-0046 §2.1, INV-8)."""
    normalized = " ".join(summary.strip().split())
    if len(normalized) < 10 or len(normalized) > 280:
        raise KnowledgeDomainValidationError(
            "Flag summary must be between 10 and 280 characters.",
            code="invalid_flag_summary_length",
        )
    _check_forbidden_text(normalized, field_name="summary", allow_urls=False, check_pii=True)
    return normalized


def validate_subject_key(subject_key: str | None) -> str | None:
    """Validate optional clustering slug ``[a-z0-9._-]{1,64}``."""
    if subject_key is None:
        return None
    normalized = subject_key.strip()
    if not normalized:
        return None
    if not _SUBJECT_KEY_RE.fullmatch(normalized):
        raise KnowledgeDomainValidationError(
            "subject_key must match ^[a-z0-9._-]{1,64}$.",
            code="invalid_subject_key",
        )
    return normalized


def validate_resource_refs(refs: Sequence[ResourceRef]) -> tuple[ResourceRef, ...]:
    """Validate and deduplicate flag resource references (0..5 items)."""
    if len(refs) > MAX_FLAG_RESOURCE_REFS:
        raise KnowledgeDomainValidationError(
            f"At most {MAX_FLAG_RESOURCE_REFS} resource_refs are permitted.",
            code="too_many_resource_refs",
        )
    seen: set[tuple[str, str]] = set()
    cleaned: list[ResourceRef] = []
    for ref in refs:
        ref_id = ref.id.strip()
        if not ref_id or len(ref_id) > 128 or "\x00" in ref_id:
            raise KnowledgeDomainValidationError(
                "Invalid resource reference identifier.", code="invalid_resource_ref"
            )
        key = (ref.kind.value, ref_id)
        if key not in seen:
            seen.add(key)
            cleaned.append(ResourceRef(kind=ref.kind, id=ref_id))
    return tuple(cleaned)


def validate_provenance_roots(roots: Sequence[ProvenanceRoot]) -> tuple[ProvenanceRoot, ...]:
    """Validate, bound (<= 64), deduplicate, and canonically sort provenance roots."""
    if len(roots) > MAX_PROVENANCE_ROOTS:
        raise KnowledgeDomainValidationError(
            f"At most {MAX_PROVENANCE_ROOTS} provenance roots are permitted (ADR-0046 §4.4).",
            code="provenance_root_limit_exceeded",
        )
    by_key: dict[tuple[str, str], ProvenanceRoot] = {}
    for root in roots:
        root_id = root.root_id.strip()
        root_rev = root.root_revision.strip()
        if not root_id or len(root_id) > 128 or not root_rev or len(root_rev) > 128:
            raise KnowledgeDomainValidationError(
                "Provenance root_id and root_revision must be 1..128 non-empty characters.",
                code="invalid_provenance_root",
            )
        if "\x00" in root_id or "\x00" in root_rev:
            raise KnowledgeDomainValidationError(
                "Provenance root fields must not contain null characters.",
                code="invalid_provenance_root",
            )
        key = (root.root_kind.value, root_id)
        if key in by_key and by_key[key].root_revision != root_rev:
            raise KnowledgeDomainValidationError(
                f"Conflicting revisions for provenance root {root.root_kind.value}:{root_id}.",
                code="conflicting_provenance_revision",
            )
        by_key[key] = ProvenanceRoot(
            root_kind=root.root_kind,
            root_id=root_id,
            root_revision=root_rev,
            revoked_at=root.revoked_at,
        )
    return tuple(sorted(by_key.values(), key=lambda r: r.canonical_tuple()))


def _str_list(value: Any, *, field_name: str, required: bool = False) -> list[str]:
    if value is None:
        if required:
            raise KnowledgeDomainValidationError(
                f"Skill field '{field_name}' is required.", code="invalid_skill_payload"
            )
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise KnowledgeDomainValidationError(
            f"Skill field '{field_name}' must be a list of strings.",
            code="invalid_skill_payload",
        )
    cleaned = [item.strip() for item in value if item.strip()]
    if required and not cleaned:
        raise KnowledgeDomainValidationError(
            f"Skill field '{field_name}' must contain at least one item.",
            code="invalid_skill_payload",
        )
    return cleaned


def render_tenant_skill_prompt(skill_id: str, payload: Mapping[str, Any]) -> str:
    """Render the bounded runtime prompt text for size/sentinel verification."""
    title = str(payload.get("title", "")).strip()
    inputs = [str(item) for item in payload.get("input", [])]
    instructions = [str(item) for item in payload.get("instructions", [])]
    outputs = [str(item) for item in payload.get("output", [])]
    evidence = [str(item) for item in payload.get("evidence", [])]
    return "\n".join(
        (
            f"Tenant task skill tenant/{skill_id}. {title}.",
            "Follow this workflow within the existing tool, evidence and approval rules.",
            "Inputs",
            *(f"- {item}" for item in inputs),
            "Workflow",
            *(f"- {item}" for item in instructions),
            "Output",
            *(f"- {item}" for item in outputs),
            "Evidence",
            *(f"- {item}" for item in evidence),
        )
    )


def validate_tenant_skill_payload(
    skill_id: str,
    payload: Mapping[str, Any],
    *,
    reserved_builtin_ids: Collection[str] = (),
) -> dict[str, Any]:
    """Structural non-escalation & anti-injection check for tenant skills (ADR-0046 §5.2)."""
    if not _SKILL_ID_RE.fullmatch(skill_id):
        raise KnowledgeDomainValidationError(
            "Tenant skill_id must match ^[a-z][a-z0-9-]{0,47}$.",
            code="invalid_skill_id",
        )
    if skill_id in reserved_builtin_ids:
        raise KnowledgeDomainValidationError(
            f"Skill ID '{skill_id}' is reserved by a built-in skill.",
            code="reserved_builtin_skill_id",
        )

    title = payload.get("title")
    if not isinstance(title, str) or not (2 <= len(title.strip()) <= 200):
        raise KnowledgeDomainValidationError(
            "Tenant skill requires a 'title' (2..200 chars).",
            code="invalid_skill_payload",
        )
    title_clean = title.strip()

    family = payload.get("family")
    if not isinstance(family, str) or family not in SKILL_ALLOWED_FAMILIES:
        raise KnowledgeDomainValidationError(
            f"Tenant skill 'family' must be one of {sorted(SKILL_ALLOWED_FAMILIES)}.",
            code="invalid_skill_payload",
        )

    required_tools = _str_list(payload.get("required_tools"), field_name="required_tools")
    disallowed_tools = [t for t in required_tools if t not in SKILL_ELIGIBLE_TOOLS]
    if disallowed_tools:
        raise KnowledgeDomainValidationError(
            f"Tenant skills may only declare eligible read-only tools "
            f"{sorted(SKILL_ELIGIBLE_TOOLS)}; disallowed: {disallowed_tools}.",
            code="skill_tool_escalation_forbidden",
        )

    triggers = _str_list(payload.get("triggers"), field_name="triggers", required=True)
    inputs = _str_list(payload.get("input"), field_name="input")
    outputs = _str_list(payload.get("output"), field_name="output", required=True)
    evidence = _str_list(payload.get("evidence"), field_name="evidence", required=True)
    instructions = _str_list(payload.get("instructions"), field_name="instructions", required=True)
    example_raw = payload.get("example", "")
    if not isinstance(example_raw, str):
        raise KnowledgeDomainValidationError(
            "Skill field 'example' must be a string.", code="invalid_skill_payload"
        )
    example = example_raw.strip()

    raw_fixtures = payload.get("test_fixtures", [])
    if not isinstance(raw_fixtures, list) or not all(isinstance(f, dict) for f in raw_fixtures):
        raise KnowledgeDomainValidationError(
            "Skill field 'test_fixtures' must be a list of objects.",
            code="invalid_skill_payload",
        )

    for field_name, values in (
        ("title", [title_clean]),
        ("triggers", triggers),
        ("input", inputs),
        ("output", outputs),
        ("evidence", evidence),
        ("instructions", instructions),
        ("example", [example] if example else []),
    ):
        for item in values:
            _check_forbidden_text(
                item, field_name=f"skill.{field_name}", allow_urls=False, check_pii=False
            )

    normalized: dict[str, Any] = {
        "title": title_clean,
        "family": family,
        "triggers": triggers,
        "input": inputs,
        "output": outputs,
        "example": example,
        "required_tools": sorted(set(required_tools)),
        "evidence": evidence,
        "instructions": instructions,
        "test_fixtures": list(raw_fixtures),
    }

    rendered = render_tenant_skill_prompt(skill_id, normalized)
    if len(rendered.encode("utf-8")) > SKILL_MAX_PROMPT_BYTES:
        raise KnowledgeDomainValidationError(
            f"Rendered tenant skill prompt exceeds the {SKILL_MAX_PROMPT_BYTES}-byte limit.",
            code="skill_prompt_too_large",
        )
    return normalized


def effective_approval_posture(
    policy: KnowledgeFactoryPolicyEntity,
    *,
    target_kind: ProposalTargetKind,
    audience_scope: AudienceScope,
    deployment_floor: ApprovalMode,
) -> ApprovalMode:
    """Compute effective posture via narrowing-only lattice (ADR-0046 §4.2)."""
    target_override = policy.target_overrides.get(target_kind.value)
    scope_override = policy.scope_overrides.get(audience_scope.value)
    return narrow_approval_mode(
        deployment_floor,
        policy.approval_posture,
        target_override,
        scope_override,
    )


def validate_policy_update(
    *,
    deployment_floor: ApprovalMode,
    approval_posture: ApprovalMode,
    target_overrides: Mapping[str, str],
    scope_overrides: Mapping[str, str],
    k_anonymity_min_users: int,
    curator_max_proposals_per_run: int,
) -> tuple[dict[str, ApprovalMode], dict[str, ApprovalMode]]:
    """Validate policy updates cannot loosen below deployment floor (ADR-0046 §4.2, T6)."""
    if is_less_restrictive(approval_posture, deployment_floor):
        raise KnowledgeDomainValidationError(
            f"approval_posture '{approval_posture.value}' cannot be less restrictive than "
            f"deployment floor '{deployment_floor.value}'.",
            code="approval_posture_below_floor",
        )

    valid_targets = {k.value for k in ProposalTargetKind}
    valid_scopes = {s.value for s in AudienceScope}
    parsed_targets: dict[str, ApprovalMode] = {}
    for target_key, raw_mode in target_overrides.items():
        if target_key not in valid_targets:
            raise KnowledgeDomainValidationError(
                f"Unknown target_overrides key: '{target_key}'.",
                code="invalid_target_override",
            )
        mode = coerce_approval_mode(raw_mode)
        assert mode is not None
        if is_less_restrictive(mode, deployment_floor):
            raise KnowledgeDomainValidationError(
                f"target_overrides['{target_key}']='{mode.value}' cannot be less restrictive "
                f"than deployment floor '{deployment_floor.value}'.",
                code="approval_posture_below_floor",
            )
        parsed_targets[target_key] = mode

    parsed_scopes: dict[str, ApprovalMode] = {}
    for scope_key, raw_mode in scope_overrides.items():
        if scope_key not in valid_scopes:
            raise KnowledgeDomainValidationError(
                f"Unknown scope_overrides key: '{scope_key}'.",
                code="invalid_scope_override",
            )
        mode = coerce_approval_mode(raw_mode)
        assert mode is not None
        if is_less_restrictive(mode, deployment_floor):
            raise KnowledgeDomainValidationError(
                f"scope_overrides['{scope_key}']='{mode.value}' cannot be less restrictive "
                f"than deployment floor '{deployment_floor.value}'.",
                code="approval_posture_below_floor",
            )
        parsed_scopes[scope_key] = mode

    if k_anonymity_min_users < 2:
        raise KnowledgeDomainValidationError(
            "k_anonymity_min_users must be at least 2.",
            code="invalid_k_anonymity_min_users",
        )
    if not (1 <= curator_max_proposals_per_run <= 100):
        raise KnowledgeDomainValidationError(
            "curator_max_proposals_per_run must be between 1 and 100.",
            code="invalid_curator_max_proposals",
        )

    return parsed_targets, parsed_scopes


def check_auto_approve_eligibility(
    proposal: KnowledgeProposalEntity,
    policy: KnowledgeFactoryPolicyEntity,
    *,
    deployment_floor: ApprovalMode,
) -> tuple[bool, str | None]:
    """Return ``(eligible, denial_code)`` for automatic promotion under ``auto_approve``."""
    if not policy.enabled:
        return False, "knowledge_factory_disabled"
    if proposal.requires_human_resolution:
        return False, "requires_human_resolution"
    if proposal.target_kind is ProposalTargetKind.ORG_MEMORY:
        return False, "org_memory_requires_human_review"

    posture = effective_approval_posture(
        policy,
        target_kind=proposal.target_kind,
        audience_scope=proposal.audience_scope,
        deployment_floor=deployment_floor,
    )
    if posture is not ApprovalMode.AUTO_APPROVE:
        return False, "posture_requires_human_review"

    if proposal.target_kind in PROPOSAL_REQUIRES_STAGING_TARGETS and (
        proposal.eval_passed is not True or not proposal.eval_gate_digest
    ):
        return False, "staging_eval_gate_required"

    return True, None


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_payload_hash(
    *,
    tenant_id: UUID,
    proposal_id: UUID,
    target_kind: ProposalTargetKind,
    target_id: str,
    base_revision: int | None,
    operation: ProposalOperation,
    exact_diff: Mapping[str, Any],
    audience_scope: AudienceScope,
    audience_revision: int,
    provenance_roots: Sequence[ProvenanceRoot],
    author_consent_refs: Sequence[AuthorConsentRef],
    eval_gate_digest: str | None,
    nonce: str,
    expires_at: datetime,
) -> str:
    """Compute canonical SHA-256 hex payload hash (ADR-0046 §4.3 schema v1)."""
    sorted_roots = [
        [root.root_kind.value, root.root_id, root.root_revision]
        for root in sorted(provenance_roots, key=lambda r: r.canonical_tuple())
    ]
    sorted_consents = [
        [ref.consent_id, ref.generation]
        for ref in sorted(author_consent_refs, key=lambda c: (c.consent_id, c.generation))
    ]
    envelope = {
        "schema_version": 1,
        "tenant_id": str(tenant_id),
        "proposal_id": str(proposal_id),
        "target_kind": target_kind.value,
        "target_id": target_id,
        "base_revision": base_revision,
        "operation": operation.value,
        "exact_diff": exact_diff,
        "audience_scope": audience_scope.value,
        "audience_revision": audience_revision,
        "provenance_roots": sorted_roots,
        "author_consent_refs": sorted_consents,
        "eval_gate_digest": eval_gate_digest,
        "nonce": nonce,
        "expires_at": expires_at.isoformat(),
    }
    return hashlib.sha256(_canonical_json(envelope).encode("utf-8")).hexdigest()


def compute_dedup_key(
    *,
    tenant_id: UUID,
    audience_scope: AudienceScope,
    scope_ref: str | None,
    target_kind: ProposalTargetKind,
    target_id: str,
    normalized_topic: str,
) -> str:
    """Deterministic cross-cadence deduplication key (ADR-0046 §3.4)."""
    envelope = {
        "tenant_id": str(tenant_id),
        "audience_scope": audience_scope.value,
        "scope_ref": scope_ref,
        "target_kind": target_kind.value,
        "target_id": target_id,
        "topic": " ".join(normalized_topic.strip().lower().split()),
    }
    return hashlib.sha256(_canonical_json(envelope).encode("utf-8")).hexdigest()


def compute_eval_gate_digest(
    *,
    target_kind: ProposalTargetKind,
    target_id: str,
    exact_diff: Mapping[str, Any],
    provenance_roots: Sequence[ProvenanceRoot],
    eval_passed: bool,
    eval_summary: str | None = None,
) -> str:
    """Compute immutable SHA-256 digest binding staging eval verification to payload_hash."""
    envelope = {
        "target_kind": target_kind.value,
        "target_id": target_id,
        "exact_diff": exact_diff,
        "provenance_roots": [
            [r.root_kind.value, r.root_id, r.root_revision]
            for r in sorted(provenance_roots, key=lambda r: r.canonical_tuple())
        ],
        "eval_passed": eval_passed,
        "eval_summary": (eval_summary or "").strip(),
    }
    return hashlib.sha256(_canonical_json(envelope).encode("utf-8")).hexdigest()
