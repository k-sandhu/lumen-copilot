"""The governed tool runner (CC-7 #207) — the single tool-invocation chokepoint.

Every tool call in the system flows through :meth:`ToolRunner.run`, and there is
**no other path** to invoke a tool (AC-N). In one place it enforces the whole
governance contract, in this fixed order:

1. **Resolve** the tool in the registry — an unknown name → ``tool_not_found``.
2. **Allow-list** (issue #207 §2 / AC-2): a tool not in the per-run allowed set →
   ``tool_not_permitted``. Enforced here, once — no bypass.
3. **Autonomy gate** (issue #218 / ADR-0011 §3): a side-effecting **T1** tool is
   gated by the assistant's EFFECTIVE autonomy (already ``min``'d to the tenant cap
   by the run assembler). At ``suggest``/``draft`` a T1 write is refused
   (``autonomy_denied``) — the assistant may only suggest/draft, not act; at
   ``act_with_approval`` and ``act_auto`` a T1 write checks the current tenant
   policy through the gate (step 4); no override needs no extra approval. T0
   read-only tools are never autonomy-gated. Ad-hoc chat (no assistant) defaults to
   ``act_auto`` and its default set is all-T0, so this step is inert there.
4. **Approval seam** (issue #207 §3 / AC-3 / INV-7): a ``requires_approval`` tool
   (T2+) — and every admitted T1 tool (step 3) — is routed to the
   :class:`~app.services.tools.types.ApprovalGate` and blocks until approved; a
   denial → ``approval_denied`` and the handler never runs. The gate may name the
   switch that refused (:class:`~app.services.tools.types.ApprovalDecision`,
   issue #502); the error CODE stays ``approval_denied`` and the typed reason
   rides alongside it into the model's reply, the trace row, the audit metadata
   (``denied_reason``) and the structured log.
5. **Bounded execute** (issue #207 §7 / AC-5): the handler runs under a per-tool
   timeout; a raised or timed-out handler → an ``ok=False`` result with a safe
   message — never a crashed stream.
6. **Uniform result** (issue #207 §4): whatever happened, produce one
   :class:`~app.domain.tools.ToolResult`.
7. **Audit + trace** (issue #207 §4/§5 / AC-4 / INV-6): commit approval-bearing
   ``tool.invoked`` intent before execution and correlate its separately committed
   ``tool.result`` outcome (#518). Other calls retain the ordered finalise audit
   path. Both flow through the one audit sink, and write a
   ``tool_invocations`` row — for **every** invocation, including a governance
   denial or a failure, so the trace has no silent gap.

Layering (ADR-0004): ``services/`` orchestration. It composes the registry, the
approval gate, the ``db/`` ``ToolInvocationRepository``, and the audit sink; it
returns a domain :class:`ToolResult` and leaks no adapter/vendor type upward.
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import json
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from copy import deepcopy
from dataclasses import dataclass, replace
from itertools import count
from uuid import UUID, uuid4, uuid5

from app.core.logging import get_logger
from app.db.repositories import ToolInvocationRepository
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AuditOutcome, AutonomyLevel
from app.domain.llm import ToolCall
from app.domain.tool_schema import legacy_arguments, validate_arguments
from app.domain.tools import (
    APPROVAL_REASON_RECORD_INVALID,
    APPROVAL_SCOPE_CLIENT_AUTO_APPROVE,
    APPROVAL_SCOPE_CLIENT_USER_CONFIRMED,
    APPROVAL_SCOPE_POLICY_AUTO_APPROVE,
    APPROVAL_SCOPE_TENANT_PREAPPROVAL,
    APPROVAL_SCOPE_USER_INTERACTIVE,
    ERROR_APPROVAL_DENIED,
    ERROR_AUTONOMY_DENIED,
    ERROR_BAD_ARGS,
    ERROR_NOT_FOUND,
    ERROR_NOT_PERMITTED,
    ERROR_TOOL_ERROR,
    ERROR_TOOL_TIMEOUT,
    ApprovalMode,
    RiskTier,
    ToolHandlerResult,
    ToolResult,
)
from app.domain.web_query_privacy import WebQueryPrivacy
from app.observability import observe_tool
from app.services.audit import AuditSink
from app.services.tools.registry import UnknownToolError, get_tool
from app.services.tools.types import (
    ApprovalDecision,
    ApprovalGate,
    ApprovalRecord,
    ApprovalRequest,
    DenyAllApprovalGate,
    ToolCancellationPending,
    ToolContext,
    ToolDefinition,
)

log = get_logger(__name__)


@dataclass
class _WebExecution:
    task: asyncio.Task[ToolResult]
    origin: str
    waiters: int = 0


# The isolated call-scope factory a concurrent dispatcher passes into
# :meth:`ToolRunner.run` (ADR-0016 §5, #412): each invocation yields the
# per-call :class:`ToolContext` the handler executes against — its own
# tenant-bound ``AsyncSession``-backed collaborators — and may bound the
# dispatcher's concurrency (the runtime's factory acquires the batch semaphore
# on enter). Entered only after governance passes; exited before the ordered
# finalise persists.
CallScopeFactory = Callable[[], AbstractAsyncContextManager[ToolContext]]


class _AutonomyDecision(enum.Enum):
    """How the run's effective autonomy resolves a side-effecting (T1) tool (#218).

    ``ALLOW`` = execute automatically (``act_auto``); ``APPROVE`` = route through the
    approval seam (``act_with_approval``); ``DENY`` = refuse — the assistant's level
    (``suggest``/``draft``) may not take a side effect at all.
    """

    ALLOW = "allow"
    APPROVE = "approve"
    DENY = "deny"


def _requires_autonomy_approval(definition: ToolDefinition) -> bool:
    """True for a side-effecting **T1** tool — the one autonomy gates at run time (#218).

    A T0 read-only tool is never autonomy-gated; a T2+ tool is already governed by the
    approval seam (``requires_approval``) regardless of autonomy, and T2+ stays out of
    MVP scope. So the autonomy gate concerns exactly the reversible-internal-write tier
    (``T1``, not ``requires_approval``): write_file, run_python's file effects.
    """
    return definition.risk_tier is RiskTier.T1 and not definition.requires_approval


def hash_args(arguments: dict[str, object]) -> str:
    """A stable, non-reversible hash of a tool call's arguments (spec 0004 §2.4).

    The ``tool_invocations`` row and the audit metadata store an argument **hash**,
    not the raw args — so the trace does not duplicate potentially sensitive
    argument text while a reviewer can still correlate identical calls. Keys are
    sorted so ``{"a":1,"b":2}`` and ``{"b":2,"a":1}`` hash equal; non-JSON values
    fall back to ``repr`` so hashing never itself raises.
    """
    try:
        canonical = json.dumps(arguments, sort_keys=True, default=repr, ensure_ascii=False)
    except (TypeError, ValueError):  # pragma: no cover — default=repr makes this unreachable
        canonical = repr(arguments)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ToolRunner:
    """Runs one tool call through the full governance path (the CC-7 gateway).

    Constructed per answer with the run's collaborators: the ``allowed`` tool set
    resolved from the session/assistant (issue #207 §2 — default = the three
    retrieval tools for ad-hoc chat), the tenant-scoped
    :class:`ToolInvocationRepository`, the :class:`AuditSink`, and the request
    correlation (``request_id``/``source_ip``) the audit events carry. The
    approval ``gate`` defaults to :class:`DenyAllApprovalGate` (inert for T0;
    fail-closed for any gated tool until a real approval flow is wired).

    ``extra_tools`` is the per-run set of **dynamic** :class:`ToolDefinition`s that
    are not in the static ``impls/`` registry — namely the tenant's registered MCP
    tools (issue #227, namespaced ``mcp:<slug>:<tool>``). They are tenant-scoped and
    resolved fresh each run from :mod:`app.services.tools.mcp_bridge`, so they are
    passed in here rather than globally registered (a global static registration
    could leak an MCP server across tenants — INV-1). Resolution consults
    ``extra_tools`` first, then the static registry; the allow-list / approval /
    audit path (below) is then **identical** for a dynamic MCP tool and a native one
    — MCP adds no second pipeline (ADR-0012 §6).

    ``autonomy`` is the run's EFFECTIVE :class:`~app.domain.entities.AutonomyLevel`
    (issue #218) — the assistant's configured level already ``min``'d to the tenant
    admin cap by the run assembler. It gates side-effecting **T1** tools (below);
    read-only T0 tools are never affected. It defaults to ``ACT_AUTO`` so ad-hoc chat
    (no assistant) is unchanged — the ad-hoc default set is all-T0, so the gate is
    inert there.
    """

    def __init__(
        self,
        *,
        allowed: frozenset[str],
        invocations: ToolInvocationRepository,
        audit: AuditSink,
        actor: AuditActor,
        request_id: str,
        source_ip: str,
        session_id: UUID | None = None,
        gate: ApprovalGate | None = None,
        extra_tools: Mapping[str, ToolDefinition] | None = None,
        autonomy: AutonomyLevel = AutonomyLevel.ACT_AUTO,
        approval_required_tools: frozenset[str] = frozenset(),
    ) -> None:
        self._allowed = allowed
        self._invocations = invocations
        self._audit = audit
        self._actor = actor
        self._request_id = request_id
        self._source_ip = source_ip
        self._session_id = session_id
        self._gate: ApprovalGate = gate or DenyAllApprovalGate()
        self._extra_tools: Mapping[str, ToolDefinition] = extra_tools or {}
        self._autonomy = autonomy
        self._approval_required_tools = approval_required_tools
        self._invocation_namespace = uuid4()
        # Per-turn dispatch counter (#397, #412): a runner lives exactly one
        # answer turn, so this is the per-message ordinal the trace orders by.
        # Ordinals are claimed AT DISPATCH — the serial path claims at ``run``
        # entry; a concurrent dispatcher preassigns per call, in dispatch
        # order, via :meth:`claim_ordinal` before fanning out.
        self._ordinal = count()
        # The serialized persistence coordinator (ADR-0016 §5, #412):
        # ``_finalise`` writes (two audit events + the ``tool_invocations``
        # row) flush on the runner's one DB session, which admits no concurrent
        # operations — AND the ADR requires those writes to land in DISPATCH
        # order, not completion order. The condition gates each finalise until
        # every lower ordinal has persisted, so the physical write sequence of
        # all three durable record types follows dispatch even when handlers
        # complete out of order. Uncontended (zero overhead) on the serial
        # path. Invariant: every claimed ordinal reaches ``_finalise`` or the
        # whole batch aborts (the dispatcher cancels all siblings and the
        # answer terminates) — an abandoned ordinal never leaves a live waiter.
        self._persist_gate = asyncio.Condition()
        self._next_persist_ordinal = 0
        self._persistence_aborted = False
        self._web_executions: dict[str, _WebExecution] = {}
        self._web_origins: dict[str, str] = {}
        self._web_privacy = (
            WebQueryPrivacy()
            if "web_search" in allowed and "web_search" not in self._extra_tools
            else None
        )

    def remember_private_material(self, text: str, *, name: bool = False) -> None:
        if self._web_privacy is not None:
            self._web_privacy.remember(text, name=name)

    def remember_private_question(self, text: str) -> None:
        if self._web_privacy is not None:
            self._web_privacy.remember_private_question(text)

    def _audit_call_id(self, call: ToolCall, ordinal: int) -> str:
        if call.name == "web_search":
            return str(uuid5(self._invocation_namespace, str(ordinal)))
        return call.id

    def claim_ordinal(self) -> int:
        """Preassign the next dispatch ordinal (ADR-0016 §5, #412).

        A concurrent dispatcher claims one ordinal per call, **in dispatch
        order, before fanning out** — so the trace orders by dispatch even when
        completions land out of order. Serial callers never need this:
        :meth:`run` claims its own at entry when none is passed. Synchronous on
        purpose — a mint can never interleave with another. Every claimed
        ordinal must then be passed to exactly one :meth:`run` call (the
        finalise drain persists strictly in ordinal order, so a claimed-but-
        never-run ordinal would stall its successors; the dispatcher's
        abort-the-batch error path upholds this).
        """
        return next(self._ordinal)

    async def abort_persistence(self) -> None:
        """Release ordered waiters when the dispatcher aborts the whole answer.

        Cancel workers before calling this, so an in-progress write releases the
        condition lock. No cancelled peer may persist into the failed answer's
        transaction or wait on an ordinal whose call scope never opened.
        Individual consumer cancellation in a surviving batch does not abort it.
        """
        async with self._persist_gate:
            self._persistence_aborted = True
            self._persist_gate.notify_all()

    def is_concurrency_safe(self, name: str) -> bool:
        """Whether ``name`` may join the turn's concurrent read-only batch (#412).

        True for a **static registry** read-only tool (structurally T0 and
        never approval-gated, per :class:`ToolDefinition`'s construction
        checks) and for an **unresolvable** name (its denial executes no
        handler, allocates no call scope — see :meth:`requires_call_scope` —
        and persists only through the ordered finalise drain). False for:

        * any side-effecting or gated tool — the v1 executor runs those
          serially *after* the read-only batch (ADR-0016 §5 conservatism), on
          the runtime's own context, where the approval gate's DB reads stay
          single-writer; and
        * ANY dynamic ``extra_tools`` (MCP) tool, read-only or not — an MCP
          handler is a closure over the per-run client whose auth resolver and
          ``secret.accessed`` audit are bound to the RUNTIME session, which a
          per-call scope cannot rebind. Fanning those out would race the
          shared session outside the persistence coordinator (and a raced
          secret read degrades to an anonymous outbound call). MCP fan-out
          needs per-call re-resolution (a full ADR-0016 §5 call-scope for the
          MCP seam) — deferred, tracked with the #427 amendments.
        """
        if name in self._extra_tools:
            return False
        definition = self._resolve(name)
        return definition is None or (
            definition.read_only and definition.execution_target == "server"
        )

    def requires_call_scope(self, name: str) -> bool:
        """Whether a concurrent call actually needs an isolated call scope (#412).

        Only a call that can reach **handler execution** needs one — a static,
        read-only tool that is on this run's allow-list. A denial-only call
        (unresolvable, or off the allow-list) never executes a handler and
        persists only through the coordinator, so opening a DB session for it
        would spend pool capacity on a refusal — under pool pressure that would
        turn a typed, audited denial into an infrastructure failure.
        """
        if name in self._extra_tools:
            return False
        definition = self._resolve(name)
        return (
            definition is not None
            and definition.read_only
            and definition.execution_target == "server"
            and name in self._allowed
        )

    async def refuse_budget(
        self,
        *,
        call: ToolCall,
        message_id: UUID | None,
        reason: str,
        retry_next_round: bool,
    ) -> ToolResult:
        """Record an unexecuted call through the ordered denial path (INV-6)."""
        retry = (
            "Request it again in the next round if it is still needed."
            if retry_next_round
            else "Do not retry this call; the answer's allowance is exhausted."
        )
        return await self._finalise(
            call=call,
            args_hash=hash_args({} if call.name == "web_search" else call.arguments),
            message_id=message_id,
            ordinal=self.claim_ordinal(),
            result=ToolResult.failure(
                call_id=call.id,
                name=call.name,
                error="answer_budget_exhausted",
                content=f"This call did not run because the {reason} limit was reached. {retry}",
                summary="call skipped at server limit",
                denied_reason=reason,
            ),
            outcome=AuditOutcome.DENIED,
        )

    async def run(
        self,
        *,
        call: ToolCall,
        context: ToolContext,
        message_id: UUID | None = None,
        ordinal: int | None = None,
        scope: CallScopeFactory | None = None,
    ) -> ToolResult:
        """Invoke ``call`` through the governed path inside its TOOL span (ADR-0027).

        Every outcome — denial, failure, success — closes the span with the
        returned :class:`ToolResult`; see :meth:`_run_governed` for the path.
        """
        if ordinal is None:
            ordinal = self.claim_ordinal()
        definition = self._resolve(call.name)
        with observe_tool(
            name=call.name,
            resolved_name=definition.name if definition is not None else None,
            call_id=self._audit_call_id(call, ordinal),
            arguments={} if call.name == "web_search" else call.arguments,
            ordinal=ordinal,
        ) as span:
            result = await self._run_governed(
                call=call, context=context, message_id=message_id, ordinal=ordinal, scope=scope
            )
            span.finished(result)
            return result

    async def _run_governed(
        self,
        *,
        call: ToolCall,
        context: ToolContext,
        message_id: UUID | None,
        ordinal: int,
        scope: CallScopeFactory | None,
    ) -> ToolResult:
        """Invoke ``call`` through the governed path; always return a :class:`ToolResult`.

        Never raises for a tool concern (an unknown/off-list/unapproved/failing
        tool is an ``ok=False`` result the model reads and the run recovers from).
        Emits ``tool.invoked`` before and ``tool.result`` after, and writes one
        ``tool_invocations`` row — for every outcome (AC-4/INV-6).

        ``ordinal`` is the call's trace dispatch ordinal (#412): ``None`` (the
        serial path, unchanged) claims the next one here at entry; a concurrent
        dispatcher preassigns them in dispatch order via :meth:`claim_ordinal`
        BEFORE fanning out, so the trace orders by dispatch even when
        completions land out of order (ADR-0016 §5).

        ``scope`` is the optional **isolated call-scope factory** (ADR-0016 §5,
        #412): an async context manager yielding the per-call
        :class:`ToolContext` a concurrent handler executes against (its own
        tenant-bound session + collaborators). Governance (resolve → allow-list
        → autonomy → approval) runs FIRST, on the base ``context``'s identity —
        a denial never opens the scope, so a refused call costs no session.
        The scope closes as soon as the handler returns, BEFORE the ordered
        finalise below — a completed call never holds its session (or the
        dispatcher's concurrency slot, which the factory may bound) while
        waiting its turn to persist.
        """
        # #576: the invocation id derives from the ordinal ``run`` claimed (#818
        # moved claiming into the span wrapper), so retries replay one identity.
        context = replace(
            context, tool_invocation_id=uuid5(self._invocation_namespace, str(ordinal))
        )
        args_hash = hash_args({} if call.name == "web_search" else call.arguments)
        started = time.monotonic()

        # (1) Resolve. A dynamic per-run MCP tool (``extra_tools``, issue #227) is
        # tried first, then the static ``impls/`` registry. An unknown tool is denied
        # by default (deny-by-default) and never reaches the allow-list/handler.
        definition = self._resolve(call.name)

        # (2) Allow-list — the one enforcement point (AC-2 / AC-N). A tool absent
        # from the registry OR absent from this run's allowed set is refused with a
        # typed result; the handler is not invoked.
        if definition is None:
            return await self._finalise(
                call=call,
                args_hash=args_hash,
                message_id=message_id,
                ordinal=ordinal,
                result=ToolResult.failure(
                    call_id=call.id,
                    name=call.name,
                    error=ERROR_NOT_FOUND,
                    content=f"Unknown tool: {call.name}",
                    summary="unknown tool",
                    duration_ms=_elapsed_ms(started),
                ),
                outcome=AuditOutcome.DENIED,
            )
        if call.name not in self._allowed:
            return await self._finalise(
                call=call,
                args_hash=args_hash,
                message_id=message_id,
                ordinal=ordinal,
                result=ToolResult.failure(
                    call_id=call.id,
                    name=call.name,
                    error=ERROR_NOT_PERMITTED,
                    content=(
                        f"Tool {call.name!r} is not permitted for this session. "
                        "Use one of the available tools instead."
                    ),
                    summary="not permitted",
                    duration_ms=_elapsed_ms(started),
                ),
                outcome=AuditOutcome.DENIED,
            )

        # Validate after identity/governance visibility and before approval or I/O.
        # Optional provider nulls preserve the legacy documented omission default.
        # Read-only tools also omit "", "null" and [] placeholders, so a model
        # that fills every optional field never turns them into filters (#773).
        arguments = legacy_arguments(
            call.arguments, definition.json_schema, omit_placeholders=definition.read_only
        )
        argument_error = (
            "Send one valid JSON object with finite numbers and valid UTF-8 text "
            "without NUL characters, within the tool argument size limit."
            if call.argument_error is not None
            else validate_arguments(arguments, definition.json_schema)
        )
        if argument_error is not None:
            return await self._finalise(
                call=call,
                args_hash=args_hash,
                message_id=message_id,
                ordinal=ordinal,
                result=ToolResult.failure(
                    call_id=call.id,
                    name=call.name,
                    error=ERROR_BAD_ARGS,
                    content=argument_error,
                    summary="invalid arguments; correct the advertised fields",
                    duration_ms=_elapsed_ms(started),
                ),
                outcome=AuditOutcome.DENIED,
            )

        if call.name == "web_search" and self._web_privacy is not None:
            # No cache key, shared execution or outbound I/O is created before admission.
            denial = self._web_privacy.assess(arguments["query"])
            if denial is not None:
                reason = f"web_privacy_{denial.reason}"
                return await self._finalise(
                    call=call,
                    args_hash=args_hash,
                    message_id=message_id,
                    ordinal=ordinal,
                    result=ToolResult.failure(
                        call_id=call.id,
                        name=call.name,
                        error=denial.code,
                        content=denial.instruction,
                        summary="web query withheld",
                        denied_reason=reason,
                        duration_ms=_elapsed_ms(started),
                    ),
                    outcome=AuditOutcome.DENIED,
                )

        call = replace(call, arguments=arguments)
        # Approval, execution and audit must identify the same normalized call.
        # Provider nulls omitted for legacy defaults cannot leave a raw-wire hash
        # on the approval record for different handler arguments.
        args_hash = hash_args(arguments)
        context = replace(context, call_id=call.id, args_hash=args_hash)

        # (3) Autonomy gate (issue #218 / ADR-0011 §3). A side-effecting **T1** tool
        # (write_file, run_python's file effects) is gated by the run's EFFECTIVE
        # autonomy — the assistant's level already min'd to the tenant admin cap.
        #   * suggest / draft (below act_with_approval): a T1 write is REFUSED here —
        #     the assistant may only suggest/draft, not execute a side effect
        #     (autonomy_denied), the handler never runs.
        #   * act_with_approval: fall through and route the T1 tool through the approval
        #     seam below (like a higher tier), so it executes only if approved.
        #   * act_auto: fall through to the current tenant-policy check below.
        # T0 read-only tools are never autonomy-gated. This is deny-by-default: a
        # side-effecting tool needs an explicit autonomy level to run.
        if _requires_autonomy_approval(definition):
            decision = self._autonomy_decision(definition.risk_tier)
            if decision is _AutonomyDecision.DENY:
                return await self._finalise(
                    call=call,
                    args_hash=args_hash,
                    message_id=message_id,
                    ordinal=ordinal,
                    result=ToolResult.failure(
                        call_id=call.id,
                        name=call.name,
                        error=ERROR_AUTONOMY_DENIED,
                        content=(
                            f"Tool {call.name!r} takes an action this assistant's autonomy "
                            f"level ({self._autonomy.value!r}) does not permit. Raise the "
                            "assistant's autonomy to act on it."
                        ),
                        summary="autonomy denied",
                        duration_ms=_elapsed_ms(started),
                    ),
                    outcome=AuditOutcome.DENIED,
                )
            requires_gate = decision is _AutonomyDecision.APPROVE
        else:
            requires_gate = False

        # (4) Approval seam (AC-3 / INV-7). ``requires_approval`` (⇒ T2+) tools always
        # gate here; every T1 dispatch also rechecks the current tenant policy.
        # Offering tools and snapshotting approval flags before provider output
        # cannot authorise a write after an admin revokes it (#576, R1-001).
        # A denial refuses the call BEFORE the handler runs — no consequential action
        # executes without approval.
        granted: ApprovalRecord | None = None
        if (
            definition.requires_approval
            or definition.risk_tier is RiskTier.T1
            or requires_gate
            or call.name in self._approval_required_tools
        ):
            approval = _as_decision(
                await self._gate.request(
                    ApprovalRequest(
                        call_id=call.id,
                        tool_name=call.name,
                        risk_tier=definition.risk_tier,
                        principal=context.principal,
                        arguments=call.arguments,
                        arguments_hash=args_hash,
                        tool_invocation_id=context.tool_invocation_id,
                        autonomy_requires_approval=requires_gate,
                    )
                )
            )
            granted = approval.approval
            if approval.approved and not _is_valid_approval_record(
                granted,
                risk_tier=definition.risk_tier,
                args_hash=args_hash,
                execution_target=definition.execution_target,
            ):
                # INV-7 / ADR-0044 §5.1 step 5 / ADR-0045 §5.3: every T2+ invocation MUST
                # carry a verified, call-bound approval record under one of the admitted
                # scopes, and ANY approval record with a mismatched args_hash fails closed.
                approval = ApprovalDecision.deny(
                    APPROVAL_REASON_RECORD_INVALID,
                    "The approval record does not authorise this tool call. "
                    "The action was not performed.",
                )
                granted = None
            if not approval.approved:
                # (iii) the structured log (issue #502): a blocked run is
                # diagnosable from the logs alone, naming the gate that refused.
                log.warning(
                    "tool.approval_denied",
                    tool=call.name,
                    risk_tier=definition.risk_tier.value,
                    reason=approval.reason,
                )
                return await self._finalise(
                    call=call,
                    args_hash=args_hash,
                    message_id=message_id,
                    ordinal=ordinal,
                    result=ToolResult.failure(
                        call_id=call.id,
                        name=call.name,
                        error=ERROR_APPROVAL_DENIED,
                        # (i) the model-facing reply carries the specific, actionable
                        # reason when the gate gave one; the old generic line is the
                        # fallback for a gate that still answers with a bare bool.
                        content=approval.detail
                        or (
                            f"Tool {call.name!r} requires approval, which was not granted. "
                            "The action was not performed."
                        ),
                        # (ii) the tool_invocations row: the typed reason, not just
                        # "approval denied", so the trace distinguishes the gates.
                        summary=(
                            f"approval denied: {approval.reason}"
                            if approval.reason
                            else "approval denied"
                        ),
                        denied_reason=approval.reason,
                        duration_ms=_elapsed_ms(started),
                    ),
                    outcome=AuditOutcome.DENIED,
                    denied_reason=approval.reason,
                )

        invoked_event_id: UUID | None = None
        if granted is not None:
            # Commit the approval-bearing intent BEFORE any external side effect.
            # Cancellation or answer rollback cannot erase what authorised it.
            # An unavailable audit sink raises here and the handler never starts.
            intent = await self._audit.emit(
                action=AuditAction.TOOL_INVOKED,
                actor=self._actor,
                resource_type="tool",
                resource_id=call.name,
                outcome=AuditOutcome.ALLOWED,
                request_id=self._request_id,
                source_ip=self._source_ip,
                metadata={
                    "tool": call.name,
                    "call_id": self._audit_call_id(call, ordinal),
                    "args_hash": args_hash,
                    "ordinal": ordinal,
                    "session_id": str(self._session_id) if self._session_id else None,
                    "message_id": str(message_id) if message_id else None,
                    **_approval_metadata(granted),
                },
                durable=True,
            )
            invoked_event_id = intent.id

        # (5) Bounded execute (AC-5). A raised/timed-out handler becomes an
        # ok=False result — the stream never crashes. A concurrent call enters
        # its isolated scope ONLY here — after every governance gate passed —
        # and leaves it before the finalise drain (#412).
        try:
            if scope is None:
                result = await self._execute_shared(
                    definition, call, context, started, ordinal=ordinal
                )
            else:
                async with scope() as scoped_context:
                    result = await self._execute_shared(
                        definition, call, scoped_context, started, ordinal=ordinal
                    )
        except asyncio.CancelledError:
            await self._finalise(
                call=call,
                args_hash=args_hash,
                message_id=message_id,
                ordinal=ordinal,
                result=ToolResult.failure(
                    call_id=call.id,
                    name=call.name,
                    error="tool_cancelled",
                    content="The tool call was cancelled.",
                    summary="cancelled",
                    duration_ms=_elapsed_ms(started),
                ),
                outcome=AuditOutcome.ERROR,
            )
            raise
        outcome = AuditOutcome.ALLOWED if result.ok else AuditOutcome.ERROR
        return await self._finalise(
            call=call,
            args_hash=args_hash,
            message_id=message_id,
            ordinal=ordinal,
            result=result,
            outcome=outcome,
            # The EXECUTED path — the one an auditor cares about most. A refusal
            # authorised nothing, so only this call carries a record.
            approval=granted,
            invoked_event_id=invoked_event_id,
        )

    def _autonomy_decision(self, risk_tier: RiskTier) -> _AutonomyDecision:
        """Resolve a side-effecting (T1) tool against the run's effective autonomy (#218).

        ``act_auto`` ⇒ ALLOW (execute automatically); ``act_with_approval`` ⇒ APPROVE
        (route through the approval seam); ``suggest``/``draft`` ⇒ DENY (the assistant
        may only suggest/draft, not act). Only called for a T1 tool (the caller checks
        :func:`_requires_autonomy_approval`); ``risk_tier`` is threaded through for the
        approval request the caller builds.
        """
        if self._autonomy is AutonomyLevel.ACT_AUTO:
            return _AutonomyDecision.ALLOW
        if self._autonomy is AutonomyLevel.ACT_WITH_APPROVAL:
            return _AutonomyDecision.APPROVE
        # suggest / draft — below the act tiers: a side effect is not permitted.
        return _AutonomyDecision.DENY

    def _resolve(self, name: str) -> ToolDefinition | None:
        """Resolve ``name`` to a :class:`ToolDefinition`, or ``None`` (deny by default).

        A per-run dynamic MCP tool (``extra_tools``, ADR-0012 §6) takes precedence
        over the static ``impls/`` registry — the namespace ``mcp:*`` guarantees no
        collision with a native tool, so precedence only matters as a fast path. An
        unknown name (in neither) is ``None``, which the caller turns into a
        ``tool_not_found`` result.
        """
        dynamic = self._extra_tools.get(name)
        if dynamic is not None:
            return dynamic
        try:
            return get_tool(name)
        except UnknownToolError:
            return None

    async def _execute(
        self,
        definition: ToolDefinition,
        call: ToolCall,
        context: ToolContext,
        started: float,
    ) -> ToolResult:
        """Run the handler under its timeout, mapping any failure to an ok=False result."""
        # Advice must match the same allow-list enforced above, including when an
        # isolated call scope supplied a fresh or stale context (R1-001 / #610).
        context = replace(
            context,
            allowed_tools=self._allowed,
            call_id=call.id,
            args_hash=context.args_hash or hash_args(call.arguments),
        )
        timer = asyncio.timeout(definition.timeout_seconds)
        try:
            if definition.timeout_seconds is not None and definition.timeout_seconds <= 0:
                raise TimeoutError
            async with timer:
                body = await definition.handler(call.arguments, context)
            _raise_if_cancelling()
            if timer.expired():
                raise TimeoutError
        except ToolCancellationPending:
            # Unconfirmed remote cleanup is producer control flow. Converting it
            # into a tool result would let the answer falsely acknowledge Stop.
            raise
        except TimeoutError:
            _raise_if_cancelling()
            return ToolResult.failure(
                call_id=call.id,
                name=call.name,
                error=ERROR_TOOL_TIMEOUT,
                content="The tool timed out before returning a result.",
                summary="timed out",
                duration_ms=_elapsed_ms(started),
            )
        except Exception as exc:  # noqa: BLE001 — a throwing tool must not crash the run
            _raise_if_cancelling()
            # Log the error *type* only (never the message — it may carry vendor
            # details); the model gets a safe, opaque tool reply (issue #207 §7).
            log.error("tool.failed", tool=call.name, error_type=type(exc).__name__)
            return ToolResult.failure(
                call_id=call.id,
                name=call.name,
                error=ERROR_TOOL_ERROR,
                content="The tool failed to complete. You may try a different approach.",
                summary="tool error",
                duration_ms=_elapsed_ms(started),
            )
        return _complete(call, body, _elapsed_ms(started))

    async def _execute_shared(
        self,
        definition: ToolDefinition,
        call: ToolCall,
        context: ToolContext,
        started: float,
        *,
        ordinal: int,
    ) -> ToolResult:
        if (
            call.name != "web_search"
            or call.name in self._extra_tools
            or not definition.read_only
            or definition.requires_approval
        ):
            return await self._execute(definition, call, context, started)
        correlation_id = self._audit_call_id(call, ordinal)
        arguments = deepcopy(call.arguments)
        if isinstance(arguments.get("query"), str):
            arguments["query"] = arguments["query"].strip()
        key = hash_args(
            {
                "tenant": str(context.principal.tenant_id),
                "user": str(context.principal.user_id),
                "args": arguments,
            }
        )
        execution = self._web_executions.get(key)
        if (
            execution is not None
            and execution.task.done()
            and (execution.task.cancelled() or not execution.task.result().ok)
        ):
            self._web_executions.pop(key)
            execution = None
        if execution is None:
            execution = _WebExecution(
                asyncio.create_task(
                    self._execute(definition, replace(call, arguments=arguments), context, started)
                ),
                correlation_id,
            )
            self._web_executions[key] = execution
        self._web_origins[call.id] = execution.origin
        execution.waiters += 1
        try:
            result = await asyncio.shield(execution.task)
            return replace(
                result,
                call_id=call.id,
                name=call.name,
                payload=deepcopy(result.payload),
                duration_ms=_elapsed_ms(started),
                summary=(
                    result.summary
                    if execution.origin == correlation_id
                    else f"Reused identical web search: {result.summary}"
                ),
            )
        finally:
            execution.waiters -= 1
            if execution.waiters == 0 and not execution.task.done():
                execution.task.cancel()
                try:
                    await execution.task
                except asyncio.CancelledError:
                    pass
            if (
                execution.task.done()
                and (execution.task.cancelled() or not execution.task.result().ok)
                and self._web_executions.get(key) is execution
            ):
                self._web_executions.pop(key)

    async def _finalise(
        self,
        *,
        call: ToolCall,
        args_hash: str,
        message_id: UUID | None,
        ordinal: int,
        result: ToolResult,
        outcome: AuditOutcome,
        denied_reason: str | None = None,
        approval: ApprovalRecord | None = None,
        invoked_event_id: UUID | None = None,
    ) -> ToolResult:
        """Audit (invoked + result) and record the ``tool_invocations`` row (AC-4).

        Runs for **every** outcome — success, denial, or failure — so INV-6 holds:
        every returned result is audited and traced. An approved call cancelled
        during execution retains its independently committed pre-dispatch intent,
        even though it never reaches this finalise path (#518).

        The ADR-0016 §5 **serialized persistence coordinator** (#412): the
        writes flush on the runner's one DB session (which admits no concurrent
        operations) AND must land in **dispatch order** — the append-only audit
        events carry no ordering column of their own, so their physical write
        sequence is the record. The condition gates each finalise until every
        lower ordinal has persisted; completions may land in any order, the
        writes never do. Approval-gated tools execute serially; their intent is
        already committed before execution, and only their correlated result is
        emitted here. Both audit events also carry the ordinal in metadata,
        so dispatch order stays reconstructible even off-sequence readers.
        The ``finally`` advances the drain even when a write raises — the
        exception still propagates (the answer dies with a terminal), but a
        sibling finalise is never left waiting on a wedged ordinal.

        ``denied_reason`` (issue #502) is the typed sub-reason behind a
        governance denial — the specific switch that refused, carried into the
        audit metadata so an operator can tell the gates apart after the fact. It
        comes from the approval gate when the runner itself refused, and from the
        result when the handler relayed a refusal from below it (a sandbox gate).
        """
        reason = denied_reason or result.denied_reason
        # WHAT AUTHORISED THIS (#518). Spec 0004 §2.5's INV-7 was amended to admit a
        # tenant-scoped, admin-recorded pre-approval as "recorded approval" — and that
        # amendment is only defensible if the approval is genuinely IN the record. So
        # an approved T2+ invocation carries the authorising admin, the policy row that
        # granted it, and the scope of the grant. Without these the audit could say a
        # consequential action was approved but never who by, which is what made the
        # original claim hollow.
        #
        # `args_hash` above is already the call's argument hash, and the gate echoes
        # that same value back on the record — so "which call" and "which approval"
        # cannot disagree.
        approval_metadata = _approval_metadata(approval) if approval is not None else {}
        metadata = {
            "tool": call.name,
            "call_id": self._audit_call_id(call, ordinal),
            "args_hash": args_hash,
            "ok": result.ok,
            "ordinal": ordinal,
            **approval_metadata,
            **({"invoked_event_id": str(invoked_event_id)} if invoked_event_id else {}),
            **({"error": result.error} if result.error else {}),
            **({"denied_reason": reason} if reason else {}),
            **(
                {
                    "execution_call_id": self._web_origins[call.id],
                    "deduplicated": self._web_origins[call.id]
                    != self._audit_call_id(call, ordinal),
                }
                if call.id in self._web_origins
                else {}
            ),
        }
        async with self._persist_gate:
            await self._persist_gate.wait_for(
                lambda: self._persistence_aborted or self._next_persist_ordinal == ordinal
            )
            if self._persistence_aborted:
                raise asyncio.CancelledError
            try:
                if invoked_event_id is None:
                    await self._audit.emit(
                        action=AuditAction.TOOL_INVOKED,
                        actor=self._actor,
                        resource_type="tool",
                        resource_id=call.name,
                        outcome=outcome,
                        request_id=self._request_id,
                        source_ip=self._source_ip,
                        metadata=metadata,
                    )
                await self._audit.emit(
                    action=AuditAction.TOOL_RESULT,
                    actor=self._actor,
                    resource_type="tool",
                    resource_id=call.name,
                    outcome=outcome,
                    request_id=self._request_id,
                    source_ip=self._source_ip,
                    metadata={**metadata, "duration_ms": result.duration_ms},
                    durable=invoked_event_id is not None,
                )
                await self._invocations.record(
                    invocation_id=uuid5(self._invocation_namespace, str(ordinal)),
                    tool_name=call.name,
                    args_hash=args_hash,
                    ok=result.ok,
                    duration_ms=result.duration_ms,
                    session_id=self._session_id,
                    message_id=message_id,
                    error=result.error,
                    # The handler's user-safe result line ("3 passages", "13
                    # documents") persists so the thread trace can say what the
                    # tool returned (#377). Bounded by the repository; never
                    # raw args/payloads.
                    result_summary=result.summary,
                    ordinal=ordinal,
                )
            finally:
                self._next_persist_ordinal += 1
                self._persist_gate.notify_all()
        return result


def _is_valid_approval_record(
    granted: ApprovalRecord | None,
    *,
    risk_tier: RiskTier,
    args_hash: str,
    execution_target: str = "server",
) -> bool:
    """Verify ``ApprovalRecord`` integrity & scope proofs (ADR-0044 §5.1 step 5, INV-7)."""
    if granted is None:
        return not risk_tier.is_write_tier
    if granted.arguments_hash != args_hash:
        return False
    if granted.scope == APPROVAL_SCOPE_POLICY_AUTO_APPROVE:
        return (
            granted.approval_mode == ApprovalMode.AUTO_APPROVE.value
            and risk_tier is not RiskTier.T3
        )
    if granted.scope == APPROVAL_SCOPE_TENANT_PREAPPROVAL:
        return risk_tier is RiskTier.T2 and isinstance(granted.policy_id, UUID)
    if granted.scope == APPROVAL_SCOPE_USER_INTERACTIVE:
        return isinstance(granted.approval_id, UUID) and isinstance(granted.approved_by, UUID)
    if (
        execution_target == "client"
        and risk_tier is RiskTier.T2
        and granted.scope
        in (APPROVAL_SCOPE_CLIENT_AUTO_APPROVE, APPROVAL_SCOPE_CLIENT_USER_CONFIRMED)
    ):
        return isinstance(granted.approved_by, UUID)
    return False


def _approval_metadata(approval: ApprovalRecord) -> dict[str, object]:
    """Explicit null attribution remains evidence after admin deprovisioning."""
    meta: dict[str, object] = {
        "approval_scope": approval.scope,
        "approved_by": str(approval.approved_by) if approval.approved_by else None,
        "approval_policy_id": str(approval.policy_id) if approval.policy_id else None,
    }
    if approval.approval_id is not None:
        meta["approval_id"] = str(approval.approval_id)
    if approval.approval_mode is not None:
        meta["approval_mode"] = approval.approval_mode
    return meta


def _complete(call: ToolCall, body: ToolHandlerResult, duration_ms: int) -> ToolResult:
    """Fold a handler body + timing into the uniform :class:`ToolResult`.

    A handler may itself return ``ok=False`` (a tool-specific rejection, e.g. a
    malformed id) with an ``error`` code; that is passed through. Otherwise the
    body is a success. Either way the runner owns ``call_id``/``duration_ms``.
    """
    if not body.ok:
        return ToolResult.failure(
            call_id=call.id,
            name=call.name,
            error=body.error or ERROR_TOOL_ERROR,
            content=body.content,
            summary=body.summary,
            duration_ms=duration_ms,
            # A refusal the handler is only RELAYING (a sandbox gate that refused
            # below it) carries its typed reason up to the audit (issue #502).
            denied_reason=body.denied_reason,
            # Sandbox failures can have durable partial output with an inspectable run.
            payload=body.payload if call.name == "run_python" else None,
        )
    return ToolResult(
        call_id=call.id,
        name=call.name,
        ok=True,
        content=body.content,
        summary=body.summary,
        payload=body.payload,
        duration_ms=duration_ms,
        hit_count=body.hit_count,
        passages=body.passages,
        document_ids=body.document_ids,
        source_document_ids=body.source_document_ids,
    )


def _as_decision(value: bool | ApprovalDecision) -> ApprovalDecision:
    """Normalise a gate answer to an :class:`ApprovalDecision` (issue #502).

    A gate may still answer with a plain ``bool`` (a test fake, or any gate
    written before the reason seam existed); only an explicit approval allows.
    A bare ``True``/``False`` simply carries no reason, and the runner falls back
    to the generic denial line — never to executing the call.
    """
    if isinstance(value, ApprovalDecision):
        return value
    return ApprovalDecision(approved=bool(value))


def _raise_if_cancelling() -> None:
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


__all__ = ["CallScopeFactory", "ToolRunner", "hash_args"]
