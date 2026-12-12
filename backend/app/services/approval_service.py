"""Owner-checked stateless REST decision service for interactive HITL approvals (ADR-0044, #501).

Handles ``POST /api/v1/chat/streams/{stream_id}/approvals/{approval_id}`` across
any serving replica (ADR-0034):

1. Verifies the authenticated principal owns the stream and approval row
   (INV-1/INV-2). Unknown, cross-tenant, or non-owner pairs return opaque **404**
   with a durable ``permission.denied`` audit event via ``@audited_resource``.
2. Constant-time verifies ``args_hash`` against the persisted pending row. Any
   mismatch leaves the row untouched, emits a durable ``tool.approval_denied``
   (``denied_reason="approval_args_mismatch"``), and raises **409** (INV-7/INV-8).
3. Atomically transitions ``pending -> approved | denied`` before ``expires_at``
   in PostgreSQL, appends ``tool.approved`` or ``tool.approval_denied`` in the
   same transaction, commits, and publishes the correlated backplane reply to
   wake the parked ``ToolRunner`` coroutine.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal
from app.core.errors import ConflictError, NotFoundError
from app.core.logging import get_logger
from app.db.repositories import ActionApprovalRepository
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AuditOutcome
from app.domain.tools import (
    APPROVAL_REASON_ALREADY_DECIDED,
    APPROVAL_REASON_ARGS_MISMATCH,
    APPROVAL_REASON_EXPIRED,
    APPROVAL_REASON_USER_DENIED,
    APPROVAL_SCOPE_USER_INTERACTIVE,
    ActionApprovalStatus,
)
from app.realtime.backplane import Backplane
from app.services.audit import AuditSink, PermissionDeniedContext, audited_resource

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ApprovalDecisionResult:
    """Wire-ready result of recording an interactive approval decision."""

    approval_id: UUID
    stream_id: str
    status: Literal["approved", "denied"]
    decided_at: datetime


class StreamApprovalService:
    """Decide a pending in-turn tool approval on any API replica (ADR-0044)."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        backplane: Backplane,
        audit: AuditSink,
        denials: PermissionDeniedContext,
        request_id: str,
        source_ip: str,
    ) -> None:
        self._session = session
        self._tenant_id = tenant_id
        self._backplane = backplane
        self._audit = audit
        self._denials = denials
        self._request_id = request_id
        self._source_ip = source_ip
        self._repo = ActionApprovalRepository(session, tenant_id)

    @audited_resource("chat.stream.approval.decide", "action_approval", "approval_id")
    async def decide(
        self,
        *,
        stream_id: str,
        approval_id: UUID,
        principal: Principal,
        decision: Literal["approve", "deny"],
        args_hash: str,
        reason: str | None = None,
    ) -> ApprovalDecisionResult:
        """Validate owner/args_hash/state, commit decision + audit, and wake producer."""
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        if principal.tenant_id != self._tenant_id:
            raise NotFoundError("Approval request not found.")

        # Verify stream owner binding when present (and always verify row ownership below).
        stream_owner = await self._backplane.get_owner(stream_id)
        if stream_owner is not None and (
            stream_owner.tenant_id != principal.tenant_id
            or stream_owner.owner_id != principal.user_id
        ):
            raise NotFoundError("Approval request not found.")

        row = await self._repo.get_for_stream(stream_id, approval_id)
        if row is None or row.owner_id != principal.user_id:
            raise NotFoundError("Approval request not found.")

        now = datetime.now(UTC)

        # Already terminal -> 409 (INV-8: no transition out of terminal state).
        if row.status != ActionApprovalStatus.PENDING.value:
            code = (
                APPROVAL_REASON_EXPIRED
                if row.status == ActionApprovalStatus.EXPIRED.value
                else APPROVAL_REASON_ALREADY_DECIDED
            )
            raise ConflictError("Approval request has already been decided.", code=code)

        # Constant-time args_hash check (INV-7 / ADR-0044 N1): tampered hash leaves
        # the row unapproved and records a durable tool.approval_denied audit event.
        if not hmac.compare_digest(args_hash.lower(), row.args_hash.lower()):
            await self._audit.emit(
                action=AuditAction.TOOL_APPROVAL_DENIED,
                actor=AuditActor.user(principal.user_id),
                resource_type="action_approval",
                resource_id=str(approval_id),
                outcome=AuditOutcome.DENIED,
                request_id=self._request_id,
                source_ip=self._source_ip,
                metadata={
                    "approval_id": str(approval_id),
                    "tool": row.tool_name,
                    "call_id": row.call_id,
                    "stream_id": stream_id,
                    "args_hash": row.args_hash,
                    "denied_reason": APPROVAL_REASON_ARGS_MISMATCH,
                },
                durable=True,
            )
            raise ConflictError(
                "Submitted arguments hash does not match the pending tool call.",
                code=APPROVAL_REASON_ARGS_MISMATCH,
            )

        # Expiry check before transition (INV-8 / ADR-0044 N6).
        if now >= row.expires_at:
            expired = await self._repo.transition_pending(
                approval_id,
                status=ActionApprovalStatus.EXPIRED,
                reason=APPROVAL_REASON_EXPIRED,
                now=now,
            )
            if expired is not None:
                await self._audit.emit(
                    action=AuditAction.TOOL_APPROVAL_DENIED,
                    actor=AuditActor.user(principal.user_id),
                    resource_type="action_approval",
                    resource_id=str(approval_id),
                    outcome=AuditOutcome.DENIED,
                    request_id=self._request_id,
                    source_ip=self._source_ip,
                    metadata={
                        "approval_id": str(approval_id),
                        "tool": row.tool_name,
                        "call_id": row.call_id,
                        "stream_id": stream_id,
                        "args_hash": row.args_hash,
                        "denied_reason": APPROVAL_REASON_EXPIRED,
                    },
                )
                await self._session.commit()
                await self._publish_decision_safe(
                    approval_id=approval_id,
                    status=ActionApprovalStatus.EXPIRED.value,
                    decided_by=principal.user_id,
                    args_hash=row.args_hash,
                    reason=APPROVAL_REASON_EXPIRED,
                    decided_at=now,
                    ttl_seconds=120,
                )
            raise ConflictError("Approval request has expired.", code=APPROVAL_REASON_EXPIRED)

        target_status = (
            ActionApprovalStatus.APPROVED if decision == "approve" else ActionApprovalStatus.DENIED
        )
        updated = await self._repo.decide(
            approval_id,
            stream_id=stream_id,
            owner_id=principal.user_id,
            status=target_status,
            decided_by=principal.user_id,
            decision_reason=reason,
            now=now,
        )
        if updated is None:
            # Lost a race against expiry, Stop cancellation, or a duplicate POST.
            current = await self._repo.get_for_stream(stream_id, approval_id)
            if current is not None and current.status == ActionApprovalStatus.EXPIRED.value:
                raise ConflictError("Approval request has expired.", code=APPROVAL_REASON_EXPIRED)
            raise ConflictError(
                "Approval request has already been decided.",
                code=APPROVAL_REASON_ALREADY_DECIDED,
            )

        if target_status is ActionApprovalStatus.APPROVED:
            await self._audit.emit(
                action=AuditAction.TOOL_APPROVED,
                actor=AuditActor.user(principal.user_id),
                resource_type="action_approval",
                resource_id=str(approval_id),
                outcome=AuditOutcome.ALLOWED,
                request_id=self._request_id,
                source_ip=self._source_ip,
                metadata={
                    "approval_id": str(approval_id),
                    "tool": updated.tool_name,
                    "call_id": updated.call_id,
                    "stream_id": stream_id,
                    "args_hash": updated.args_hash,
                    "approval_scope": APPROVAL_SCOPE_USER_INTERACTIVE,
                    "decided_by": str(principal.user_id),
                    "approval_mode": updated.approval_mode,
                },
            )
            result_status: Literal["approved", "denied"] = "approved"
        else:
            await self._audit.emit(
                action=AuditAction.TOOL_APPROVAL_DENIED,
                actor=AuditActor.user(principal.user_id),
                resource_type="action_approval",
                resource_id=str(approval_id),
                outcome=AuditOutcome.DENIED,
                request_id=self._request_id,
                source_ip=self._source_ip,
                metadata={
                    "approval_id": str(approval_id),
                    "tool": updated.tool_name,
                    "call_id": updated.call_id,
                    "stream_id": stream_id,
                    "args_hash": updated.args_hash,
                    "denied_reason": APPROVAL_REASON_USER_DENIED,
                    **({"reason": reason} if reason else {}),
                },
            )
            result_status = "denied"

        # Commit decision + audit BEFORE publishing Redis wake-up so the woken
        # producer on any replica immediately observes the committed DB state.
        await self._session.commit()

        decided_at = updated.decided_at or now
        remaining = max(int((updated.expires_at - now).total_seconds()), 0)
        await self._publish_decision_safe(
            approval_id=approval_id,
            status=result_status,
            decided_by=principal.user_id,
            args_hash=updated.args_hash,
            reason=reason,
            decided_at=decided_at,
            ttl_seconds=max(remaining + 60, 120),
        )
        return ApprovalDecisionResult(
            approval_id=updated.id,
            stream_id=stream_id,
            status=result_status,
            decided_at=decided_at,
        )

    async def _publish_decision_safe(
        self,
        *,
        approval_id: UUID,
        status: str,
        decided_by: UUID,
        args_hash: str,
        reason: str | None,
        decided_at: datetime,
        ttl_seconds: int,
    ) -> None:
        try:
            await self._backplane.publish_reply(
                str(approval_id),
                {
                    "approval_id": str(approval_id),
                    "status": status,
                    "decided_by": str(decided_by),
                    "args_hash": args_hash,
                    "reason": reason,
                    "decided_at": decided_at.isoformat(),
                },
                ttl_seconds=ttl_seconds,
            )
        except Exception:  # noqa: BLE001 — DB commit is authoritative; producer polls on outage
            log.warning("tool_approval.publish_reply_failed", approval_id=str(approval_id))


__all__ = ["ApprovalDecisionResult", "StreamApprovalService"]
