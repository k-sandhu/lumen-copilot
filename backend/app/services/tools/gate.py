"""The policy-driven approval gate (issue #223) — the live ``ApprovalGate``.

The real :class:`~app.services.tools.types.ApprovalGate` the runner uses on the
live path, replacing the inert fail-closed
:class:`~app.services.tools.types.DenyAllApprovalGate`. Where ``DenyAllApprovalGate``
denies **every** ``requires_approval`` tool unconditionally, this gate consults the
tenant's admin-set **tool policy** (``tenant_tool_policy``, issue #223): a gated
tool is allowed to execute ONLY if an admin row has pre-approved it for the
tenant — ``enabled=true AND requires_approval=false``. This is the unlock for
``run_python`` (#231) and any write-tier tool: until an admin turns it on, it stays
denied.

**Deny-by-default and fail-closed** (spec 0004 §2.5 / mission filter #3) — and
since #502 every refusal says *which* switch refused
(:class:`~app.services.tools.types.ApprovalDecision`), because the four cases below
need four different fixes:

* No admin row for the tool ⇒ the tool's built-in default applies (the one
  ``effective_tool_decision`` Admin also shows, #576). A
  ``requires_approval`` tool has no pre-approval, so it is **denied**
  (``tool_policy_absent``); a T1 tool routed here under
  ``act_with_approval`` needs no extra approval by default (spec 0004
  §2.5), so it is **allowed** with no approval record.
* An admin row with ``enabled=false`` ⇒ denied (``tool_policy_disabled``: the
  tenant disabled the tool).
* An admin row with ``enabled=true`` but ``requires_approval=true`` ⇒ denied
  (``approval_required_unavailable``). **This is a permanent deny, not a pause**
  (issue #500): no surface in the product can grant that approval — there is no
  interactive approver in a chat turn, and the interactive flow is #501, still
  unbuilt. So the refusal states plainly that approval is required but cannot be
  obtained here, and that clearing "requires approval" is what unblocks it. It
  must never read as "disabled": the admin *did* enable the tool.
* Any error reading the policy (a DB failure) ⇒ **denied**
  (``tool_policy_unreadable``). The gate never lets a consequential action through
  on a policy it could not read (fail-closed, INV-7). The typed reason records the
  fault for the operator; the ``detail`` the model reads says only "try again
  shortly", because "the policy store is unreachable" is a live infrastructure
  signal and every ``detail`` here is prompt-injection-reachable (see
  ``domain/code_execution`` for the same split on the sandbox side).
* An admin row with ``enabled=true AND requires_approval=false`` ⇒ **allowed** (the
  admin pre-approved it for the tenant).

The runner routes ``requires_approval`` (⇒ T2+) tools and every T1 dispatch here,
including ``act_auto``, so revocation during generation takes effect before a write.
The gate is tenant-scoped at construction (the tenant resolved from
the running principal, never request input), so it can never consult another
tenant's policy (INV-1).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.db.repositories import (
    ActionApprovalRepository,
    AuditEventRepository,
    TenantToolPolicyRepository,
)
from app.db.tenant_context import bind_tenant
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import ActionApproval, AuditOutcome, TenantToolPolicy
from app.domain.tools import (
    APPROVAL_REASON_APPROVAL_UNAVAILABLE,
    APPROVAL_REASON_CANCELLED,
    APPROVAL_REASON_EXPIRED,
    APPROVAL_REASON_HEADLESS_UNAVAILABLE,
    APPROVAL_REASON_POLICY_ABSENT,
    APPROVAL_REASON_POLICY_DISABLED,
    APPROVAL_REASON_POLICY_UNREADABLE,
    APPROVAL_REASON_RECORD_INVALID,
    APPROVAL_REASON_USER_DENIED,
    APPROVAL_SCOPE_POLICY_AUTO_APPROVE,
    APPROVAL_SCOPE_TENANT_PREAPPROVAL,
    APPROVAL_SCOPE_USER_INTERACTIVE,
    ActionApprovalStatus,
    ApprovalMode,
    RiskTier,
    narrow_approval_mode,
)
from app.realtime import envelopes
from app.realtime.backplane import Backplane
from app.services.audit import AuditSink
from app.services.tool_policy_service import effective_tool_decision
from app.services.tools.registry import UnknownToolError, get_tool
from app.services.tools.types import ApprovalDecision, ApprovalRecord, ApprovalRequest

log = get_logger(__name__)

_SECRET_KEY_FRAGMENTS = (
    "secret",
    "token",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "private_key",
)
_MAX_ARG_DISPLAY_CHARS = 4000
_MAX_PREVIEW_BODY_CHARS = 16000
_DEFAULT_DB_POLL_INTERVAL_SECONDS = 2.0


class PolicyApprovalGate:
    """Approve a gated tool iff the tenant's admin policy pre-approves it (#223).

    Constructed per answer with the runtime's own DB session and the running
    tenant id (from the principal, never request input). Satisfies the
    :class:`~app.services.tools.types.ApprovalGate` Protocol structurally.
    """

    def __init__(self, session: AsyncSession, *, tenant_id: UUID) -> None:
        self._session = session
        self._tenant_id = tenant_id

    async def request(self, request: ApprovalRequest) -> ApprovalDecision:
        """Decide ``request.tool_name``, naming the switch that refused (#502).

        T2 requires an explicit recorded tenant pre-approval. Every T1 dispatch
        reaches this seam, independently of the offered-tool policy snapshot;
        absent an override it follows Admin's enabled/no-extra-approval default.
        An unreadable policy always denies.
        """
        tool = request.tool_name
        try:
            policy = await TenantToolPolicyRepository(self._session, self._tenant_id).get_by_tool(
                tool
            )
        except Exception:  # noqa: BLE001 — a policy we can't read must never allow a T2+ action
            # Fail closed (INV-7): a consequential action is refused rather than
            # executed on an unreadable policy. Log the error *type* only.
            log.error("tool_policy.gate_read_failed", tool=tool)
            return ApprovalDecision.deny(
                APPROVAL_REASON_POLICY_UNREADABLE,
                (
                    f"Tool {tool!r} could not be checked against this workspace's tool "
                    "policy, so it was refused rather than run unchecked. Try again "
                    "shortly."
                ),
            )
        # The ONE effective decision (#576) — the same resolution Admin's
        # listing and the runtime's offered set use. Dynamic tools carry their
        # trusted tier from the runner; T2 still requires recorded pre-approval.
        try:
            registry_requires_approval = get_tool(tool).requires_approval
        except UnknownToolError:
            registry_requires_approval = request.risk_tier.is_write_tier
        decision = effective_tool_decision(
            tool_name=tool,
            override=policy,
            registry_requires_approval=registry_requires_approval,
        )
        if policy is None:
            if not decision.requires_approval:
                # A T1 tool at either acting autonomy level with
                # no override follows the default Admin shows — enabled, no
                # extra approval (spec 0004 §2.5). Nothing was pre-approved,
                # so the allow carries no approval record; the runner only
                # demands one for T2+ (INV-7 unchanged).
                return ApprovalDecision.allow()
            return ApprovalDecision.deny(
                APPROVAL_REASON_POLICY_ABSENT,
                (
                    f"Tool {tool!r} is not enabled for this workspace — no tool policy "
                    "grants it. An admin can enable it under Admin → Tool governance."
                ),
            )
        if not decision.enabled:
            return ApprovalDecision.deny(
                APPROVAL_REASON_POLICY_DISABLED,
                (
                    f"Tool {tool!r} is switched off for this workspace. An admin can "
                    "enable it under Admin → Tool governance."
                ),
            )
        if decision.requires_approval:
            # Issue #500 — say the honest thing. The admin enabled the tool but left
            # it flagged "requires approval", and NOTHING in the product can grant
            # that approval: a chat turn has no approver, and the interactive flow is
            # #501 (unbuilt). So this is a permanent refusal, and the message must
            # point at the flag rather than at the enable switch that is already on.
            return ApprovalDecision.deny(
                APPROVAL_REASON_APPROVAL_UNAVAILABLE,
                (
                    f"Tool {tool!r} is enabled but still marked 'requires approval', and "
                    "there is no approver on this surface, so it cannot be approved and "
                    "the call was refused. An admin must clear 'requires approval' for "
                    "it under Admin → Tool governance to pre-approve it."
                ),
            )
        if not request.risk_tier.is_write_tier:
            # T1 policy permission is not a recorded T2 tenant pre-approval.
            return ApprovalDecision.allow()
        # Pre-approved for the tenant: enabled AND no longer requiring approval.
        #
        # INV-7 admits this as a "recorded approval" only since the spec 0004 §2.5
        # amendment (#518), and only because the approval is genuinely recorded: the
        # admin who set the row, the row itself, and a hash of the arguments the grant
        # covered all travel with the decision into `tool_invocations` and the
        # `tool.invoked` audit event. Before that, an allow carried nothing at all, so
        # "recorded approval" described a boolean.
        #
        # It is still a TENANT-wide grant, not per-invocation review: a prompt-injected
        # call in a pre-approved tenant executes. That residual risk is stated in the
        # amended invariant and is what #501 removes.
        return ApprovalDecision.allow(
            ApprovalRecord(
                scope=APPROVAL_SCOPE_TENANT_PREAPPROVAL,
                policy_id=policy.id,
                # May be None: `updated_by` is SET NULL, so a grant outlives the admin
                # who made it. Recording None is honest; inventing an identity is not.
                approved_by=policy.updated_by,
                arguments_hash=request.arguments_hash,
            )
        )


def _redact_args(value: Any, *, _depth: int = 0) -> Any:
    """Redact likely-secret keys and bound string lengths for human review display."""
    if _depth > 6:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            lower = key_str.lower()
            if any(frag in lower for frag in _SECRET_KEY_FRAGMENTS):
                redacted[key_str] = "[REDACTED]"
            else:
                redacted[key_str] = _redact_args(v, _depth=_depth + 1)
        return redacted
    if isinstance(value, list):
        return [_redact_args(item, _depth=_depth + 1) for item in value[:50]]
    if isinstance(value, str):
        if len(value) > _MAX_ARG_DISPLAY_CHARS:
            return value[:_MAX_ARG_DISPLAY_CHARS] + "…"
        return value
    return value


def _build_approval_summary(request: ApprovalRequest) -> str:
    """Server-authored bounded human-readable summary of a pending tool call."""
    tool = request.tool_name
    args = request.arguments
    if tool == "run_python":
        return "Execute Python code in isolated sandbox"
    if tool == "write_file":
        filename = args.get("filename")
        if isinstance(filename, str) and filename.strip():
            return f"Write file '{filename.strip()[:120]}'"
        return "Write workspace artifact file"
    if tool.startswith("local."):
        target = args.get("path") or args.get("command")
        if isinstance(target, str) and target.strip():
            return f"Run desktop action {tool} ({target.strip()[:120]})"
        return f"Run desktop action {tool}"
    if tool.startswith("mcp:"):
        return f"Invoke external tool '{tool[:120]}'"
    return f"Invoke tool '{tool[:120]}'"


def _build_approval_preview(request: ApprovalRequest) -> dict[str, Any] | None:
    """Optional structured preview for rich UI/Desktop confirmation dialogs."""
    tool = request.tool_name
    args = request.arguments
    if tool == "run_python":
        code = args.get("code")
        if isinstance(code, str):
            return {
                "kind": "code",
                "title": "Python sandbox code",
                "body": code[:_MAX_PREVIEW_BODY_CHARS],
            }
    if tool == "write_file":
        filename = args.get("filename")
        content = args.get("content")
        preview: dict[str, Any] = {
            "kind": "file_diff",
            "title": "Write artifact",
        }
        if isinstance(filename, str) and filename.strip():
            preview["targetPath"] = filename.strip()[:1024]
        if isinstance(content, str):
            preview["body"] = content[:_MAX_PREVIEW_BODY_CHARS]
        return preview
    if tool == "local.exec":
        cmd = args.get("command")
        if isinstance(cmd, str):
            return {
                "kind": "command",
                "title": "Local command",
                "body": cmd[:_MAX_PREVIEW_BODY_CHARS],
            }
    if tool.startswith("mcp:"):
        return {
            "kind": "external_write",
            "title": f"External tool {tool[:160]}",
        }
    return None


class InteractiveApprovalGate:
    """Unified configurable approval posture & HITL gate (ADR-0044, #501).

    Composes per-tenant tool policy enforcement with the cascading
    ``approval_mode`` narrowing lattice:

    * ``auto_approve`` *(default)*: enabled T1/T2 server tools and local client
      tools execute without pausing, recording an attributable
      ``ApprovalRecord(scope="policy_auto_approve", ...)`` so ``INV-6`` durable
      pre-dispatch auditing remains complete. Explicit ``enabled=false`` rows
      still refuse (``tool_policy_disabled``); T3 tools are never auto-approved.
    * ``confirm_writes``: T2+ server tools (unless explicitly pre-approved by an
      admin row ``enabled=true, requires_approval=false``) and mutating local
      tools pause for interactive human approval (``user_interactive``); T1 runs
      unless ``act_with_approval`` or an explicit ``requires_approval=true`` row
      requires confirmation.
    * ``confirm_all``: all T1/T2/T3 and local client tools require interactive
      per-invocation human approval (overriding ``tenant_preapproval``).

    On non-interactive surfaces (headless runs, subagents, Assistant Test), any
    call requiring ``user_interactive`` fails closed immediately (0s wait) with
    ``approval_headless_unavailable``.
    """

    def __init__(
        self,
        *,
        tenant_id: UUID,
        owner_id: UUID,
        sessionmaker: async_sessionmaker[AsyncSession] | None = None,
        policy_session: AsyncSession | None = None,
        backplane: Backplane | None = None,
        stream_id: str | None = None,
        session_id: UUID | None = None,
        message_id: UUID | None = None,
        run_id: UUID | None = None,
        next_seq: Callable[[], Awaitable[int]] | None = None,
        request_id: str = "unknown",
        source_ip: str = "system",
        approval_mode: ApprovalMode = ApprovalMode.AUTO_APPROVE,
        interactive: bool = True,
        ttl_seconds: int = 300,
        deadline_at: float | None = None,
        poll_interval_seconds: float = _DEFAULT_DB_POLL_INTERVAL_SECONDS,
    ) -> None:
        self._tenant_id = tenant_id
        self._owner_id = owner_id
        self._sessionmaker = sessionmaker
        self._policy_session = policy_session
        self._backplane = backplane
        self._stream_id = stream_id
        self._session_id = session_id
        self._message_id = message_id
        self._run_id = run_id
        self._next_seq = next_seq
        self._request_id = request_id
        self._source_ip = source_ip
        self._approval_mode = narrow_approval_mode(approval_mode)
        self._interactive = interactive
        self._ttl_seconds = max(1, int(ttl_seconds))
        self._deadline_at = deadline_at
        self._poll_interval_seconds = max(0.05, float(poll_interval_seconds))
        self._fallback_seq = 0

    def _resolve_sessionmaker(self) -> async_sessionmaker[AsyncSession]:
        if self._sessionmaker is not None:
            return self._sessionmaker
        if self._policy_session is not None and isinstance(self._policy_session.bind, AsyncEngine):
            return async_sessionmaker(self._policy_session.bind, expire_on_commit=False)
        raise RuntimeError(
            "InteractiveApprovalGate requires a sessionmaker or engine-bound session"
        )

    async def _alloc_seq(self) -> int:
        if self._next_seq is not None:
            return await self._next_seq()
        seq = self._fallback_seq
        self._fallback_seq += 1
        return seq

    async def _read_policy(self, tool_name: str) -> TenantToolPolicy | None:
        if self._policy_session is not None:
            return await TenantToolPolicyRepository(
                self._policy_session, self._tenant_id
            ).get_by_tool(tool_name)
        factory = self._resolve_sessionmaker()
        async with factory() as session:
            await bind_tenant(session, self._tenant_id)
            return await TenantToolPolicyRepository(session, self._tenant_id).get_by_tool(tool_name)

    async def request(self, request: ApprovalRequest) -> ApprovalDecision:
        """Evaluate ``request`` under the active ``approval_mode`` and tenant policy."""
        tool = request.tool_name
        try:
            policy = await self._read_policy(tool)
        except Exception:  # noqa: BLE001 — fail closed on policy read error (INV-7)
            log.error("tool_policy.gate_read_failed", tool=tool)
            return ApprovalDecision.deny(
                APPROVAL_REASON_POLICY_UNREADABLE,
                (
                    f"Tool {tool!r} could not be checked against this workspace's tool "
                    "policy, so it was refused rather than run unchecked. Try again "
                    "shortly."
                ),
            )

        # Hard kill-switch: an explicit enabled=false row ALWAYS denies, even in auto_approve.
        if policy is not None and not policy.enabled:
            return ApprovalDecision.deny(
                APPROVAL_REASON_POLICY_DISABLED,
                (
                    f"Tool {tool!r} is switched off for this workspace. An admin can "
                    "enable it under Admin → Tool governance."
                ),
            )

        mode = self._approval_mode
        is_client = request.execution_target == "client"

        # T3 (destructive/irreversible external) is NEVER auto-approved (ADR-0044 §2.1).
        if request.risk_tier is RiskTier.T3:
            return await self._request_interactive(
                request,
                effective_mode=(
                    ApprovalMode.CONFIRM_ALL if mode is ApprovalMode.AUTO_APPROVE else mode
                ),
            )

        # Mode 0: auto_approve (default minimum-friction posture, ADR-0044 §2.1/§2.3).
        if mode is ApprovalMode.AUTO_APPROVE:
            if not is_client and not request.risk_tier.is_write_tier:
                # ADR-0044 §2.3: T0/T1 server tools run as plain allow under auto_approve;
                # T2 server tools and client tools carry an attributable policy_auto_approve record.
                return ApprovalDecision.allow()
            return ApprovalDecision.allow(
                ApprovalRecord(
                    scope=APPROVAL_SCOPE_POLICY_AUTO_APPROVE,
                    policy_id=policy.id if policy is not None else None,
                    approved_by=None,
                    approval_mode=ApprovalMode.AUTO_APPROVE.value,
                    arguments_hash=request.arguments_hash,
                )
            )

        # Mode 2: confirm_all — every T1/T2/T3 and local tool requires user_interactive.
        if mode is ApprovalMode.CONFIRM_ALL:
            if request.risk_tier is RiskTier.T0 and not is_client:
                return ApprovalDecision.allow()
            return await self._request_interactive(request, effective_mode=mode)

        # Mode 1: confirm_writes (ADR-0044 §2.3).
        if request.risk_tier is RiskTier.T2:
            if (
                policy is not None
                and policy.enabled
                and not policy.requires_approval
                and not is_client
            ):
                return ApprovalDecision.allow(
                    ApprovalRecord(
                        scope=APPROVAL_SCOPE_TENANT_PREAPPROVAL,
                        policy_id=policy.id,
                        approved_by=policy.updated_by,
                        approval_mode=ApprovalMode.CONFIRM_WRITES.value,
                        arguments_hash=request.arguments_hash,
                    )
                )
            return await self._request_interactive(request, effective_mode=mode)

        if request.risk_tier is RiskTier.T1:
            if request.autonomy_requires_approval or (
                policy is not None and policy.requires_approval
            ):
                return await self._request_interactive(request, effective_mode=mode)
            return ApprovalDecision.allow()

        # T0 / local.read under confirm_writes: allowed unless explicitly flagged requires_approval.
        if policy is not None and policy.requires_approval:
            return await self._request_interactive(request, effective_mode=mode)
        return ApprovalDecision.allow()

    async def _request_interactive(
        self,
        request: ApprovalRequest,
        *,
        effective_mode: ApprovalMode,
    ) -> ApprovalDecision:
        """Run the unified correlated HITL pause/resume flow (ADR-0044 §4.2)."""
        tool = request.tool_name
        if not self._interactive or self._stream_id is None or self._backplane is None:
            return ApprovalDecision.deny(
                APPROVAL_REASON_HEADLESS_UNAVAILABLE,
                (
                    f"Tool {tool!r} requires interactive human approval, which cannot be "
                    "obtained on a non-interactive run. The action was not performed."
                ),
            )

        ttl = float(self._ttl_seconds)
        if self._deadline_at is not None:
            ttl = min(ttl, self._deadline_at - time.monotonic())
        if ttl <= 0:
            return ApprovalDecision.deny(
                APPROVAL_REASON_EXPIRED,
                f"Approval window for tool {tool!r} elapsed before it could be requested.",
            )

        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=ttl)
        summary = _build_approval_summary(request)
        invocation_id = request.tool_invocation_id or uuid4()

        # 1. Persist pending approval + durable tool.approval_requested in an independent tx
        #    so any API replica serving POST .../approvals/{id} sees it immediately and no
        #    DB transaction is held open during the human wait.
        try:
            approval = await self._create_pending_approval(
                request=request,
                invocation_id=invocation_id,
                effective_mode=effective_mode,
                summary=summary,
                expires_at=expires_at,
            )
        except Exception:  # noqa: BLE001 — fail closed if DB cannot persist approval
            log.error("tool_approval.create_failed", tool=tool)
            return ApprovalDecision.deny(
                APPROVAL_REASON_POLICY_UNREADABLE,
                (
                    f"Tool {tool!r} could not record an approval request, so it was "
                    "refused. Try again shortly."
                ),
            )

        # 2. Publish event:approval_request on the chat stream (replayed on WS reconnect).
        preview = _build_approval_preview(request)
        event_data: dict[str, Any] = {
            "approvalId": str(approval.id),
            "callId": request.call_id,
            "tool": tool,
            "riskTier": request.risk_tier.value,
            "executionTarget": request.execution_target,
            "args": _redact_args(request.arguments),
            "argsHash": request.arguments_hash,
            "summary": summary,
            "expiresAt": expires_at.isoformat(),
            "approvalMode": effective_mode.value,
        }
        if preview is not None:
            event_data["preview"] = preview

        await self._backplane.publish(
            self._stream_id,
            envelopes.event(
                self._stream_id,
                await self._alloc_seq(),
                name="approval_request",
                data=event_data,
            ),
        )

        # 3. Park on correlated backplane reply (respecting _CANCEL_PREFIX cancellation),
        #    falling back to bounded DB polling on backplane outage (ADR-0044 N15).
        try:
            await self._backplane.await_reply(
                str(approval.id),
                timeout_seconds=ttl,
                stream_id=self._stream_id,
            )
        except asyncio.CancelledError:
            await self._cancel_pending_shielded(approval)
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            return ApprovalDecision.deny(
                APPROVAL_REASON_CANCELLED,
                f"Approval for tool {tool!r} was cancelled. The action was not performed.",
            )
        except Exception:  # noqa: BLE001 — Redis outage resilience: poll Postgres until terminal
            log.warning("tool_approval.backplane_wait_fallback", approval_id=str(approval.id))
            poll_result = await self._poll_until_settled(approval, expires_at=expires_at)
            if poll_result == "cancelled":
                await self._cancel_pending_shielded(approval)
                return ApprovalDecision.deny(
                    APPROVAL_REASON_CANCELLED,
                    f"Approval for tool {tool!r} was cancelled. The action was not performed.",
                )
            if poll_result == "db_error":
                return ApprovalDecision.deny(
                    APPROVAL_REASON_POLICY_UNREADABLE,
                    (
                        f"Tool {tool!r} could not verify approval state, so it was "
                        "refused. Try again shortly."
                    ),
                )

        # 4. Authoritative PostgreSQL reconciliation + single-use consumption (INV-7).
        return await self._reconcile_and_consume(
            approval=approval,
            request=request,
            effective_mode=effective_mode,
        )

    async def _create_pending_approval(
        self,
        *,
        request: ApprovalRequest,
        invocation_id: UUID,
        effective_mode: ApprovalMode,
        summary: str,
        expires_at: datetime,
    ) -> ActionApproval:
        factory = self._resolve_sessionmaker()
        async with factory() as session, session.begin():
            await bind_tenant(session, self._tenant_id)
            repo = ActionApprovalRepository(session, self._tenant_id)
            approval = await repo.create(
                owner_id=self._owner_id,
                stream_id=self._stream_id,
                session_id=self._session_id,
                message_id=self._message_id,
                run_id=self._run_id,
                call_id=request.call_id,
                tool_invocation_id=invocation_id,
                tool_name=request.tool_name,
                risk_tier=request.risk_tier.value,
                execution_target=request.execution_target,
                delivery_mode="in_turn",
                approval_mode=effective_mode.value,
                args_hash=request.arguments_hash,
                summary=summary,
                expires_at=expires_at,
            )
            audit = AuditSink(AuditEventRepository(session, self._tenant_id))
            await audit.emit(
                action=AuditAction.TOOL_APPROVAL_REQUESTED,
                actor=AuditActor.user(self._owner_id),
                resource_type="action_approval",
                resource_id=str(approval.id),
                outcome=AuditOutcome.ALLOWED,
                request_id=self._request_id,
                source_ip=self._source_ip,
                metadata={
                    "approval_id": str(approval.id),
                    "tool": request.tool_name,
                    "call_id": request.call_id,
                    "stream_id": self._stream_id,
                    "args_hash": request.arguments_hash,
                    "risk_tier": request.risk_tier.value,
                    "execution_target": request.execution_target,
                    "approval_mode": effective_mode.value,
                    "expires_at": expires_at.isoformat(),
                },
            )
            return approval

    async def _poll_until_settled(self, approval: ActionApproval, *, expires_at: datetime) -> str:
        """Bounded DB reconciliation loop when Redis pub/sub is unreachable (ADR-0044 N15)."""
        factory = self._resolve_sessionmaker()
        while True:
            if self._backplane is not None and self._stream_id is not None:
                try:
                    if await self._backplane.is_cancelled(self._stream_id):
                        return "cancelled"
                except Exception:  # noqa: BLE001 — backplane still down; rely on DB
                    pass
            try:
                async with factory() as session:
                    await bind_tenant(session, self._tenant_id)
                    row = await ActionApprovalRepository(session, self._tenant_id).get(approval.id)
            except Exception:  # noqa: BLE001
                log.error("tool_approval.poll_db_failed", approval_id=str(approval.id))
                return "db_error"
            if row is None or row.status != ActionApprovalStatus.PENDING.value:
                return "settled"
            remaining = (expires_at - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                return "expired"
            await asyncio.sleep(min(self._poll_interval_seconds, remaining))

    async def _cancel_pending_shielded(self, approval: ActionApproval) -> None:
        """Transition a pending approval to ``cancelled`` and emit audit + WS resolution."""

        async def _cleanup() -> None:
            now = datetime.now(UTC)
            factory = self._resolve_sessionmaker()
            transitioned: ActionApproval | None = None
            try:
                async with factory() as session, session.begin():
                    await bind_tenant(session, self._tenant_id)
                    repo = ActionApprovalRepository(session, self._tenant_id)
                    transitioned = await repo.transition_pending(
                        approval.id,
                        status=ActionApprovalStatus.CANCELLED,
                        reason=APPROVAL_REASON_CANCELLED,
                        now=now,
                    )
                    if transitioned is not None:
                        audit = AuditSink(AuditEventRepository(session, self._tenant_id))
                        await audit.emit(
                            action=AuditAction.TOOL_APPROVAL_DENIED,
                            actor=AuditActor.user(self._owner_id),
                            resource_type="action_approval",
                            resource_id=str(approval.id),
                            outcome=AuditOutcome.DENIED,
                            request_id=self._request_id,
                            source_ip=self._source_ip,
                            metadata={
                                "approval_id": str(approval.id),
                                "tool": approval.tool_name,
                                "call_id": approval.call_id,
                                "stream_id": approval.stream_id,
                                "args_hash": approval.args_hash,
                                "denied_reason": APPROVAL_REASON_CANCELLED,
                            },
                        )
            except Exception:  # noqa: BLE001
                log.error("tool_approval.cancel_cleanup_failed", approval_id=str(approval.id))
            if transitioned is not None:
                await self._publish_resolved(
                    approval,
                    status=ActionApprovalStatus.CANCELLED.value,
                    resolved_at=now,
                    reason=APPROVAL_REASON_CANCELLED,
                )

        await asyncio.shield(_cleanup())

    async def _reconcile_and_consume(
        self,
        *,
        approval: ActionApproval,
        request: ApprovalRequest,
        effective_mode: ApprovalMode,
    ) -> ApprovalDecision:
        """Authoritative DB reconciliation & atomic single-use claim (ADR-0044 §3.1/§4.3)."""
        now = datetime.now(UTC)
        factory = self._resolve_sessionmaker()
        try:
            async with factory() as session, session.begin():
                await bind_tenant(session, self._tenant_id)
                repo = ActionApprovalRepository(session, self._tenant_id)
                row = await repo.get(approval.id)
                if row is None:
                    return ApprovalDecision.deny(
                        APPROVAL_REASON_RECORD_INVALID,
                        "The approval record could not be found. The action was not performed.",
                    )
                if row.status == ActionApprovalStatus.PENDING.value:
                    expired = await repo.transition_pending(
                        approval.id,
                        status=ActionApprovalStatus.EXPIRED,
                        reason=APPROVAL_REASON_EXPIRED,
                        now=now,
                    )
                    if expired is not None:
                        audit = AuditSink(AuditEventRepository(session, self._tenant_id))
                        await audit.emit(
                            action=AuditAction.TOOL_APPROVAL_DENIED,
                            actor=AuditActor.user(self._owner_id),
                            resource_type="action_approval",
                            resource_id=str(approval.id),
                            outcome=AuditOutcome.DENIED,
                            request_id=self._request_id,
                            source_ip=self._source_ip,
                            metadata={
                                "approval_id": str(approval.id),
                                "tool": approval.tool_name,
                                "call_id": approval.call_id,
                                "stream_id": approval.stream_id,
                                "args_hash": approval.args_hash,
                                "denied_reason": APPROVAL_REASON_EXPIRED,
                            },
                        )
                        row = expired
                    else:
                        # A concurrent REST decision won the exact boundary race.
                        reloaded = await repo.get(approval.id)
                        if reloaded is None:
                            return ApprovalDecision.deny(
                                APPROVAL_REASON_RECORD_INVALID,
                                "The approval record could not be found. "
                                "The action was not performed.",
                            )
                        row = reloaded

                if row.status == ActionApprovalStatus.APPROVED.value:
                    consumed = await repo.consume(
                        approval.id,
                        args_hash=request.arguments_hash,
                        now=now,
                    )
                    if consumed is None:
                        return ApprovalDecision.deny(
                            APPROVAL_REASON_RECORD_INVALID,
                            "The approval record was already used or does not match "
                            "this tool call. The action was not performed.",
                        )
                    row = consumed
        except Exception:  # noqa: BLE001 — fail closed on DB fault
            log.error("tool_approval.reconcile_failed", approval_id=str(approval.id))
            return ApprovalDecision.deny(
                APPROVAL_REASON_POLICY_UNREADABLE,
                (
                    f"Tool {request.tool_name!r} could not verify approval state, so it "
                    "was refused. Try again shortly."
                ),
            )

        resolved_at = row.decided_at or now
        await self._publish_resolved(
            approval,
            status=row.status,
            resolved_at=resolved_at,
            reason=row.decision_reason,
        )

        if row.status == ActionApprovalStatus.APPROVED.value:
            return ApprovalDecision.allow(
                ApprovalRecord(
                    scope=APPROVAL_SCOPE_USER_INTERACTIVE,
                    approval_id=row.id,
                    approved_by=row.decided_by,
                    approval_mode=effective_mode.value,
                    arguments_hash=request.arguments_hash,
                )
            )
        if row.status == ActionApprovalStatus.DENIED.value:
            return ApprovalDecision.deny(
                APPROVAL_REASON_USER_DENIED,
                (
                    f"The user denied approval for tool {request.tool_name!r}. "
                    "The action was not performed."
                ),
            )
        if row.status == ActionApprovalStatus.EXPIRED.value:
            return ApprovalDecision.deny(
                APPROVAL_REASON_EXPIRED,
                (
                    f"Approval for tool {request.tool_name!r} expired before a decision "
                    "was received. The action was not performed."
                ),
            )
        return ApprovalDecision.deny(
            APPROVAL_REASON_CANCELLED,
            (
                f"Approval for tool {request.tool_name!r} was cancelled. "
                "The action was not performed."
            ),
        )

    async def _publish_resolved(
        self,
        approval: ActionApproval,
        *,
        status: str,
        resolved_at: datetime,
        reason: str | None = None,
    ) -> None:
        if self._backplane is None or self._stream_id is None:
            return
        try:
            await self._backplane.publish(
                self._stream_id,
                envelopes.event(
                    self._stream_id,
                    await self._alloc_seq(),
                    name="approval_resolved",
                    data={
                        "approvalId": str(approval.id),
                        "callId": approval.call_id,
                        "tool": approval.tool_name,
                        "status": status,
                        "resolvedAt": resolved_at.isoformat(),
                        "reason": reason,
                    },
                ),
            )
        except Exception:  # noqa: BLE001 — best-effort UI dismissal after durable state commit
            log.warning("tool_approval.publish_resolved_failed", approval_id=str(approval.id))


CompositeApprovalGate = InteractiveApprovalGate

__all__ = ["CompositeApprovalGate", "InteractiveApprovalGate", "PolicyApprovalGate"]
