"""Remote-to-local client tool bridge & capability governance (ADR-0045, issue #1118).

Composes cleanly with :class:`~app.services.tools.runner.ToolRunner` via its
``extra_tools`` seam (the same dynamic-tool path established by ``mcp_bridge.py``),
with zero overlap with ``#501`` server-side approval gate internals:

1. :func:`resolve_client_tools` computes the per-run set of client-executed tools
   (**only** when ``interactive=True``, ``lane is None``, and ``client_capabilities``
   is present — NEVER in headless Celery runs, Assistant Test previews, web chats,
   or ``corpus``/``web``/``sql`` single-lane subagents), intersecting desktop
   ``advertised_tools``, assistant allow-list (when present), and tenant tool policy.
2. :class:`ClientToolBridge` binds each permitted ``execution_target="client"``
   :class:`ToolDefinition` to a handler that:
   - commits a durable, content-free ``local_tool.invoked`` audit event BEFORE
     dispatch;
   - registers authoritative :class:`PendingClientToolCall` state on the backplane;
   - publishes ``event:client_tool_request`` (``callId``, ``runId``, ``tool``,
     ``args``, ``argsHash``, ``timeoutMs``, effective modes);
   - awaits EITHER the correlated result from ``POST .../tool-results/{callId}``,
     OR stream cancellation (Stop) via ``backplane.wait_cancel`` / task cancellation,
     OR the per-call wall-clock deadline;
   - on Stop or timeout, immediately transitions pending state, publishes
     ``event:client_tool_cancel``, commits content-free ``local_tool.cancelled``
     audit, and resolves cleanly.
3. :class:`ClientAwareApprovalGate` wraps any inner :class:`ApprovalGate`
   (``PolicyApprovalGate`` in production): server tools pass straight through
   untouched; client tools honor tenant policy disablement, monotonic mode floors,
   and ADR-0045's default ``auto_approve`` posture with a recorded
   ``client_auto_approve`` :class:`ApprovalRecord`.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal
from app.core.logging import get_logger
from app.db.repositories import TenantToolPolicyRepository
from app.domain.audit import AuditAction, AuditActor
from app.domain.client_tools import (
    ClientCapabilities,
    ClientToolResultPayload,
    ClientToolState,
    LocalApprovalMode,
    LocalSandboxMode,
    PendingClientToolCall,
    SingleLaneKind,
    max_approval_mode,
    max_sandbox_mode,
)
from app.domain.entities import AuditOutcome, TenantToolPolicy
from app.domain.tools import (
    APPROVAL_REASON_APPROVAL_UNAVAILABLE,
    APPROVAL_REASON_POLICY_DISABLED,
    APPROVAL_REASON_POLICY_UNREADABLE,
    APPROVAL_SCOPE_CLIENT_AUTO_APPROVE,
    ERROR_NOT_PERMITTED,
    ERROR_TOOL_CANCELLED,
    ERROR_TOOL_ERROR,
    ERROR_TOOL_TIMEOUT,
    ToolHandlerResult,
)
from app.realtime import envelopes
from app.realtime.backplane import ClientToolBackplane
from app.services.audit import AuditSink
from app.services.tools.builtins.local_tools import (
    LOCAL_EVIDENCE_TOOL_NAMES,
    LOCAL_EXEC,
    LOCAL_TOOL_DEFINITIONS,
    is_client_tool_name,
)
from app.services.tools.runner import hash_args
from app.services.tools.types import (
    ApprovalDecision,
    ApprovalGate,
    ApprovalRecord,
    ApprovalRequest,
    ToolContext,
    ToolDefinition,
)

log = get_logger(__name__)

_MAX_MODEL_RESULT_CHARS = 32_000
_MAX_EXEC_TIMEOUT_MS = 300_000
_DEFAULT_FS_TIMEOUT_MS = 30_000
_DEFAULT_EXEC_TIMEOUT_MS = 120_000


def strip_client_tools(names: frozenset[str]) -> frozenset[str]:
    """Remove every client-executed tool name from an allow-list (hard exclusion)."""
    return frozenset(name for name in names if not is_client_tool_name(name))


def filter_client_tool_names(
    *,
    interactive: bool,
    capabilities: ClientCapabilities | None,
    blocked: set[str] | frozenset[str] = frozenset(),
    assistant_allowed: frozenset[str] | None = None,
    lane: SingleLaneKind | None = None,
) -> frozenset[str]:
    """Resolve which built-in ``local.*`` tools may be offered on this turn.

    Hard invariants (ADR-0045 §4.2):
    - Non-interactive runs (headless Celery, Assistant Test previews) → empty set.
    - Single-lane subagents (``corpus`` / ``web`` / ``sql``) → empty set.
    - Missing ``client_capabilities`` (web browser chats) → empty set.
    - Intersects known built-in client tools with ``capabilities.advertised_tools``,
      removes tenant-blocked tools, and intersects with ``assistant_allowed`` when
      an assistant config is pinned.
    """
    if not interactive or capabilities is None or lane is not None:
        return frozenset()
    permitted = frozenset(LOCAL_TOOL_DEFINITIONS.keys()) & capabilities.advertised_tools
    if assistant_allowed is not None:
        permitted = permitted & assistant_allowed
    return permitted - set(blocked)


def _effective_approval_mode(
    *,
    capabilities: ClientCapabilities,
    override: TenantToolPolicy | None,
) -> LocalApprovalMode:
    """Monotonic approval mode floor combining client posture and tenant policy."""
    tenant_floor: LocalApprovalMode = "auto_approve"
    if override is not None and override.requires_approval:
        tenant_floor = "confirm_writes"
    return max_approval_mode(capabilities.local_approval_mode, tenant_floor)


def _effective_sandbox_mode(
    *,
    capabilities: ClientCapabilities,
    tenant_floor: LocalSandboxMode = "workspace_scoped",
) -> LocalSandboxMode:
    """Monotonic sandbox mode floor combining client posture and tenant floor."""
    return max_sandbox_mode(capabilities.local_sandbox_mode, tenant_floor)


def _timeout_ms_for(definition: ToolDefinition, args: dict[str, Any]) -> int:
    if definition.name == LOCAL_EXEC:
        raw = args.get("timeout_ms")
        if isinstance(raw, int) and 1_000 <= raw <= _MAX_EXEC_TIMEOUT_MS:
            return raw
        return _DEFAULT_EXEC_TIMEOUT_MS
    if definition.timeout_seconds is not None and definition.timeout_seconds > 0:
        return int(definition.timeout_seconds * 1000)
    return _DEFAULT_FS_TIMEOUT_MS


def _render_client_result(
    tool_name: str,
    payload: ClientToolResultPayload,
) -> str:
    """Format a settled client tool result into bounded model-facing text."""
    if not payload.ok:
        msg = (payload.error_message or "").strip()
        code = payload.error_code or ERROR_TOOL_ERROR
        return msg or f"Local tool {tool_name!r} failed ({code})."

    body = payload.result
    if isinstance(body, str):
        text = body
    elif body is None:
        text = "Completed."
    else:
        text = json.dumps(body, ensure_ascii=False, indent=2)
    if len(text) > _MAX_MODEL_RESULT_CHARS:
        text = text[:_MAX_MODEL_RESULT_CHARS] + "\n[Truncated local tool output.]"
    elif payload.truncated:
        text = text + "\n[Truncated local tool output.]"
    return text


class ClientToolBridge:
    """Per-stream dispatcher for ``execution_target="client"`` tools (ADR-0045 §4)."""

    def __init__(
        self,
        *,
        backplane: ClientToolBackplane,
        stream_id: str,
        principal: Principal,
        capabilities: ClientCapabilities,
        audit: AuditSink,
        actor: AuditActor,
        request_id: str,
        source_ip: str,
        next_seq: Callable[[], Awaitable[int]],
        sync_seq: Callable[[int], None] | None = None,
        session_id: UUID | None = None,
        tenant_overrides: Mapping[str, TenantToolPolicy] | None = None,
        tenant_sandbox_floor: LocalSandboxMode = "workspace_scoped",
    ) -> None:
        self._backplane = backplane
        self._stream_id = stream_id
        self._principal = principal
        self._capabilities = capabilities
        self._audit = audit
        self._actor = actor
        self._request_id = request_id
        self._source_ip = source_ip
        self._next_seq = next_seq
        self._sync_seq = sync_seq
        self._session_id = session_id
        self._tenant_overrides: Mapping[str, TenantToolPolicy] = tenant_overrides or {}
        self._tenant_sandbox_floor: LocalSandboxMode = tenant_sandbox_floor

    def build_tools(
        self,
        *,
        interactive: bool = True,
        blocked: set[str] | frozenset[str] = frozenset(),
        assistant_allowed: frozenset[str] | None = None,
        lane: SingleLaneKind | None = None,
    ) -> dict[str, ToolDefinition]:
        """Build per-run bound :class:`ToolDefinition`s for permitted client tools."""
        permitted = filter_client_tool_names(
            interactive=interactive,
            capabilities=self._capabilities,
            blocked=blocked,
            assistant_allowed=assistant_allowed,
            lane=lane,
        )
        bound: dict[str, ToolDefinition] = {}
        for name in sorted(permitted):
            base = LOCAL_TOOL_DEFINITIONS[name]
            bound[name] = replace(base, handler=self._make_handler(base))
        return bound

    def _make_handler(
        self, definition: ToolDefinition
    ) -> Callable[[dict[str, Any], ToolContext], Awaitable[ToolHandlerResult]]:
        async def _handler(args: dict[str, Any], ctx: ToolContext) -> ToolHandlerResult:
            return await self.dispatch(definition=definition, args=args, ctx=ctx)

        return _handler

    async def dispatch(
        self,
        *,
        definition: ToolDefinition,
        args: dict[str, Any],
        ctx: ToolContext,
    ) -> ToolHandlerResult:
        """Publish ``event:client_tool_request`` and await the correlated callback."""
        if definition.execution_target != "client":
            return ToolHandlerResult(
                content=f"Tool {definition.name!r} is not a client-executed tool.",
                ok=False,
                error=ERROR_NOT_PERMITTED,
                summary="invalid execution target",
            )
        if definition.name not in self._capabilities.advertised_tools:
            return ToolHandlerResult(
                content=(
                    f"Local tool {definition.name!r} was not advertised by this desktop client."
                ),
                ok=False,
                error=ERROR_NOT_PERMITTED,
                summary="not advertised",
            )

        call_id = ctx.call_id or f"local-{uuid4().hex[:16]}"
        args_hash = ctx.args_hash or hash_args(args)
        run_id = str(uuid4())
        raw_root_id = args.get("workspace_root_id")
        workspace_root_id = str(raw_root_id) if isinstance(raw_root_id, str) else None
        override = self._tenant_overrides.get(definition.name)
        approval_mode_effective = _effective_approval_mode(
            capabilities=self._capabilities, override=override
        )
        sandbox_mode_effective = _effective_sandbox_mode(
            capabilities=self._capabilities, tenant_floor=self._tenant_sandbox_floor
        )
        timeout_ms = _timeout_ms_for(definition, args)
        deadline_epoch_ms = int(time.time() * 1000) + timeout_ms

        # Content-free pre-dispatch intent audit (ADR-0045 §5.3 & §7.2):
        # commits independently before any workstation event is published.
        invoked_event = await self._audit.emit(
            action=AuditAction.LOCAL_TOOL_INVOKED,
            actor=self._actor,
            resource_type="local_tool",
            resource_id=definition.name,
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "tool_name": definition.name,
                "call_id": call_id,
                "args_hash": args_hash,
                "device_id": self._capabilities.device_id,
                "workspace_root_id": workspace_root_id,
                "approval_mode_effective": approval_mode_effective,
                "sandbox_mode_effective": sandbox_mode_effective,
                "approval_scope": (
                    APPROVAL_SCOPE_CLIENT_AUTO_APPROVE
                    if approval_mode_effective == "auto_approve"
                    else "client_user_confirmed"
                ),
                "approved_by": str(self._principal.user_id),
                "policy_id": str(override.id) if override is not None else None,
                "session_id": str(self._session_id) if self._session_id else None,
            },
            durable=True,
        )

        pending = PendingClientToolCall(
            stream_id=self._stream_id,
            call_id=call_id,
            run_id=run_id,
            owner_id=self._principal.user_id,
            tenant_id=self._principal.tenant_id,
            tool_name=definition.name,
            args_hash=args_hash,
            device_id=self._capabilities.device_id,
            workspace_root_id=workspace_root_id,
            approval_mode_effective=approval_mode_effective,
            sandbox_mode_effective=sandbox_mode_effective,
            deadline_epoch_ms=deadline_epoch_ms,
            state="running",
            invoked_event_id=invoked_event.id,
        )
        await self._backplane.register_client_tool_pending(pending)

        stream_output = (
            bool(args.get("stream_output", True)) if definition.name == LOCAL_EXEC else False
        )
        request_seq = await self._next_seq()
        await self._backplane.publish(
            self._stream_id,
            envelopes.event(
                self._stream_id,
                request_seq,
                name="client_tool_request",
                data={
                    "callId": call_id,
                    "runId": run_id,
                    "tool": definition.name,
                    "args": args,
                    "argsHash": args_hash,
                    "workspaceRootId": workspace_root_id,
                    "approvalModeEffective": approval_mode_effective,
                    "sandboxModeEffective": sandbox_mode_effective,
                    "timeoutMs": timeout_ms,
                    "streamOutput": stream_output,
                },
            ),
        )

        result_task = asyncio.create_task(
            self._backplane.wait_client_tool_result(self._stream_id, call_id)
        )
        cancel_task = asyncio.create_task(self._backplane.wait_cancel(self._stream_id))
        try:
            done, pending_tasks = await asyncio.wait(
                {result_task, cancel_task},
                timeout=timeout_ms / 1000.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending_tasks:
                task.cancel()
            await asyncio.gather(*pending_tasks, return_exceptions=True)

            if not done:
                await self._abort_call(
                    call_id=call_id,
                    tool_name=definition.name,
                    reason="timeout",
                    state="expired",
                    invoked_event_id=invoked_event.id,
                )
                return ToolHandlerResult(
                    content=f"Local tool {definition.name!r} timed out before returning a result.",
                    ok=False,
                    error=ERROR_TOOL_TIMEOUT,
                    summary="local tool timeout",
                )

            if cancel_task in done and result_task not in done:
                await self._abort_call(
                    call_id=call_id,
                    tool_name=definition.name,
                    reason="user_cancelled",
                    state="cancelled",
                    invoked_event_id=invoked_event.id,
                )
                return ToolHandlerResult(
                    content="The local tool call was cancelled.",
                    ok=False,
                    error=ERROR_TOOL_CANCELLED,
                    summary="local tool cancelled",
                )

            settled = result_task.result()
        except asyncio.CancelledError:
            result_task.cancel()
            cancel_task.cancel()
            await asyncio.gather(result_task, cancel_task, return_exceptions=True)
            await asyncio.shield(
                self._abort_call(
                    call_id=call_id,
                    tool_name=definition.name,
                    reason="user_cancelled",
                    state="cancelled",
                    invoked_event_id=invoked_event.id,
                )
            )
            raise
        finally:
            await self._sync_stream_seq()

        return self._to_handler_result(definition=definition, settled=settled, run_id=run_id)

    async def _sync_stream_seq(self) -> None:
        if self._sync_seq is None:
            return
        try:
            last_seq = await self._backplane.get_last_seq(self._stream_id)
            self._sync_seq(last_seq + 1)
        except Exception as exc:  # noqa: BLE001 — best-effort seq alignment
            log.warning("client_tool.sync_seq_failed", error_type=type(exc).__name__)

    async def _abort_call(
        self,
        *,
        call_id: str,
        tool_name: str,
        reason: str,
        state: ClientToolState,
        invoked_event_id: UUID,
    ) -> None:
        target_state: ClientToolState = "expired" if state == "expired" else "cancelled"
        await self._backplane.update_client_tool_state(self._stream_id, call_id, target_state)
        await self._sync_stream_seq()
        cancel_seq = await self._next_seq()
        await self._backplane.publish(
            self._stream_id,
            envelopes.event(
                self._stream_id,
                cancel_seq,
                name="client_tool_cancel",
                data={"callId": call_id, "reason": reason},
            ),
        )
        await self._audit.emit(
            action=AuditAction.LOCAL_TOOL_CANCELLED,
            actor=self._actor,
            resource_type="local_tool",
            resource_id=tool_name,
            outcome=AuditOutcome.ERROR,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "tool_name": tool_name,
                "call_id": call_id,
                "device_id": self._capabilities.device_id,
                "invoked_event_id": str(invoked_event_id),
                "reason": reason,
            },
            durable=True,
        )

    def _to_handler_result(
        self,
        *,
        definition: ToolDefinition,
        settled: ClientToolResultPayload,
        run_id: str,
    ) -> ToolHandlerResult:
        evidence_payload: list[dict[str, Any]] = []
        if settled.ok and definition.name in LOCAL_EVIDENCE_TOOL_NAMES:
            for item in settled.local_evidence:
                evidence_payload.append(
                    {
                        "workspaceRootId": item.workspace_root_id,
                        "workspaceRootLabel": self._capabilities.label_for_workspace(
                            item.workspace_root_id
                        ),
                        "relativePath": item.relative_path,
                        "lineStart": item.line_start,
                        "lineEnd": item.line_end,
                        "contentSha256": item.content_sha256,
                        "snippet": item.snippet,
                    }
                )
        payload: dict[str, Any] = {
            "sourceType": "local",
            "runId": run_id,
            "deviceId": self._capabilities.device_id,
            "result": settled.result,
            "truncated": settled.truncated,
            "localEvidence": evidence_payload,
        }
        if settled.execution_meta is not None:
            payload["executionMeta"] = settled.execution_meta.to_dict()

        content = _render_client_result(definition.name, settled)
        if not settled.ok:
            return ToolHandlerResult(
                content=content,
                ok=False,
                error=settled.error_code or ERROR_TOOL_ERROR,
                summary=settled.error_code or "local tool error",
                payload=payload,
            )
        summary = (
            f"local tool ok ({len(evidence_payload)} excerpt(s))"
            if evidence_payload
            else "local tool ok"
        )
        return ToolHandlerResult(
            content=content,
            ok=True,
            summary=summary,
            payload=payload,
            hit_count=len(evidence_payload),
        )


class ClientAwareApprovalGate:
    """Composes client-tool approval policy cleanly over any inner :class:`ApprovalGate`.

    Server-executed tools delegate 100% unchanged to ``inner`` (zero overlap with
    ``#501``). Client-executed tools consult tenant policy disablement and the
    monotonic ``local_approval_mode`` floor (ADR-0045 §5.1–§5.3).
    """

    def __init__(
        self,
        *,
        inner: ApprovalGate,
        session: AsyncSession,
        tenant_id: UUID,
        capabilities: ClientCapabilities,
    ) -> None:
        self._inner = inner
        self._session = session
        self._tenant_id = tenant_id
        self._capabilities = capabilities

    async def request(self, request: ApprovalRequest) -> bool | ApprovalDecision:
        if not is_client_tool_name(request.tool_name):
            return await self._inner.request(request)

        try:
            override = await TenantToolPolicyRepository(self._session, self._tenant_id).get_by_tool(
                request.tool_name
            )
        except Exception:  # noqa: BLE001 — fail-closed on unreadable policy (INV-7)
            log.error("client_tool.policy_read_failed", tool=request.tool_name)
            return ApprovalDecision.deny(
                APPROVAL_REASON_POLICY_UNREADABLE,
                (
                    f"Local tool {request.tool_name!r} could not be checked against this "
                    "workspace's tool policy, so it was refused. Try again shortly."
                ),
            )

        if override is not None and not override.enabled:
            return ApprovalDecision.deny(
                APPROVAL_REASON_POLICY_DISABLED,
                (
                    f"Local tool {request.tool_name!r} is disabled by your workspace "
                    "administrator under Admin → Tool governance."
                ),
            )

        effective_mode = _effective_approval_mode(
            capabilities=self._capabilities, override=override
        )
        if effective_mode == "auto_approve":
            return ApprovalDecision.allow(
                ApprovalRecord(
                    scope=APPROVAL_SCOPE_CLIENT_AUTO_APPROVE,
                    policy_id=override.id if override is not None else None,
                    approved_by=request.principal.user_id,
                    arguments_hash=request.arguments_hash,
                )
            )

        return ApprovalDecision.deny(
            APPROVAL_REASON_APPROVAL_UNAVAILABLE,
            (
                f"Local tool {request.tool_name!r} requires interactive approval under "
                f"mode {effective_mode!r}, which was not granted. The action was not performed."
            ),
        )


__all__ = [
    "ClientAwareApprovalGate",
    "ClientToolBridge",
    "filter_client_tool_names",
    "strip_client_tools",
]
