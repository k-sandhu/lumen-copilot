"""Stateless REST callback service for remote-to-local client tools (ADR-0045 §4.6).

Owns owner/tenant verification (``INV-1``/``INV-2`` via ``PermissionDeniedContext``),
``args_hash`` and sandbox-floor validation, single-use correlation settlement
(409 on duplicate or mismatch), content-free ``local_tool.result`` /
``local_tool.denied`` auditing (``INV-6``), and live ``event:code_output`` chunk
relay onto the stream backplane.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.auth.principal import Principal
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.domain.audit import AuditAction, AuditActor
from app.domain.client_tools import (
    MAX_CLIENT_TOOL_OUTPUT_CHUNK_BYTES,
    MAX_CLIENT_TOOL_OUTPUT_TOTAL_BYTES,
    ClientToolResultPayload,
    PendingClientToolCall,
    sandbox_mode_satisfies,
)
from app.domain.entities import AuditOutcome
from app.realtime import envelopes
from app.realtime.backplane import Backplane, ClientToolBackplane
from app.services.audit import AuditSink, PermissionDeniedContext, audited_resource


@dataclass(frozen=True, slots=True)
class ClientToolCallbackReceipt:
    """Acknowledgement returned by ``POST .../tool-results/{call_id}``."""

    status: Literal["recorded"]
    call_id: str


class ClientToolCallbackService:
    """Owner-checked stateless callback handler for client-executed tools (#1118)."""

    def __init__(
        self,
        *,
        backplane: Backplane,
        audit: AuditSink,
        denials: PermissionDeniedContext,
        request_id: str,
        source_ip: str,
    ) -> None:
        self._backplane = backplane
        self._audit = audit
        self._denials = denials
        self._request_id = request_id
        self._source_ip = source_ip

    async def _require_owned_pending(
        self,
        *,
        stream_id: str,
        call_id: str,
        principal: Principal,
        attempted_action: str,
    ) -> tuple[ClientToolBackplane, PendingClientToolCall]:
        self._denials.assert_user(principal.tenant_id, principal.user_id)
        if not isinstance(self._backplane, ClientToolBackplane):
            await self._denials.emit(
                resource_type="chat_stream",
                resource_id=stream_id,
                attempted_action=attempted_action,
                reason="not_visible",
            )
            raise NotFoundError("Chat stream not found.")
        owner = await self._backplane.get_owner(stream_id)
        if (
            owner is None
            or owner.owner_id != principal.user_id
            or owner.tenant_id != principal.tenant_id
        ):
            await self._denials.emit(
                resource_type="chat_stream",
                resource_id=stream_id,
                attempted_action=attempted_action,
                reason="not_visible",
            )
            raise NotFoundError("Chat stream not found.")
        pending = await self._backplane.get_client_tool_pending(stream_id, call_id)
        if (
            pending is None
            or pending.owner_id != principal.user_id
            or pending.tenant_id != principal.tenant_id
        ):
            await self._denials.emit(
                resource_type="chat_stream",
                resource_id=stream_id,
                attempted_action=attempted_action,
                reason="not_visible",
            )
            raise NotFoundError("Client tool call not found.")
        return self._backplane, pending

    @audited_resource("chat.stream.client_tool_result", "chat_stream", "stream_id")
    async def submit_result(
        self,
        *,
        stream_id: str,
        call_id: str,
        principal: Principal,
        payload: ClientToolResultPayload,
    ) -> ClientToolCallbackReceipt:
        """Validate, settle once, audit content-free, and wake the awaiting bridge."""
        backplane, pending = await self._require_owned_pending(
            stream_id=stream_id,
            call_id=call_id,
            principal=principal,
            attempted_action="chat.stream.client_tool_result",
        )
        actor = AuditActor.user(principal.user_id)

        if payload.args_hash != pending.args_hash:
            await self._audit.emit(
                action=AuditAction.LOCAL_TOOL_DENIED,
                actor=actor,
                resource_type="local_tool",
                resource_id=pending.tool_name,
                outcome=AuditOutcome.DENIED,
                request_id=self._request_id,
                source_ip=self._source_ip,
                metadata={
                    "tool_name": pending.tool_name,
                    "call_id": call_id,
                    "device_id": pending.device_id,
                    "expected_args_hash": pending.args_hash,
                    "received_args_hash": payload.args_hash,
                    "reason": "args_hash_mismatch",
                    **(
                        {"invoked_event_id": str(pending.invoked_event_id)}
                        if pending.invoked_event_id
                        else {}
                    ),
                },
                durable=True,
            )
            raise ConflictError(
                "Tool result arguments hash does not match the dispatched call.",
                code="args_hash_mismatch",
            )

        if (
            payload.execution_meta is not None
            and payload.execution_meta.sandbox_mode_applied is not None
            and not sandbox_mode_satisfies(
                payload.execution_meta.sandbox_mode_applied, pending.sandbox_mode_effective
            )
        ):
            await self._audit.emit(
                action=AuditAction.LOCAL_TOOL_DENIED,
                actor=actor,
                resource_type="local_tool",
                resource_id=pending.tool_name,
                outcome=AuditOutcome.DENIED,
                request_id=self._request_id,
                source_ip=self._source_ip,
                metadata={
                    "tool_name": pending.tool_name,
                    "call_id": call_id,
                    "device_id": pending.device_id,
                    "required_sandbox_mode": pending.sandbox_mode_effective,
                    "applied_sandbox_mode": payload.execution_meta.sandbox_mode_applied,
                    "reason": "sandbox_mode_downgrade",
                },
                durable=True,
            )
            raise ConflictError(
                "Reported sandbox mode is weaker than the required policy floor.",
                code="sandbox_mode_downgrade",
            )

        if pending.state in ("settled", "cancelled", "expired"):
            raise ConflictError(
                "Client tool call has already been settled or cancelled.",
                code="client_tool_already_settled",
            )

        # Content-free terminal outcome audit (ADR-0045 §7.2, INV-6): commit
        # durably BEFORE waking the awaiting bridge so an audit failure never
        # delivers an unaudited tool result.
        meta = payload.execution_meta
        await self._audit.emit(
            action=AuditAction.LOCAL_TOOL_RESULT,
            actor=actor,
            resource_type="local_tool",
            resource_id=pending.tool_name,
            outcome=AuditOutcome.ALLOWED if payload.ok else AuditOutcome.ERROR,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "tool_name": pending.tool_name,
                "call_id": call_id,
                "args_hash": pending.args_hash,
                "device_id": pending.device_id,
                "ok": payload.ok,
                "error_code": payload.error_code,
                "duration_ms": payload.duration_ms,
                "truncated": payload.truncated,
                "local_evidence_count": len(payload.local_evidence),
                "approval_mode_applied": meta.approval_mode_applied if meta else None,
                "sandbox_mode_applied": meta.sandbox_mode_applied if meta else None,
                "exit_code": meta.exit_code if meta else None,
                **(
                    {"invoked_event_id": str(pending.invoked_event_id)}
                    if pending.invoked_event_id
                    else {}
                ),
            },
            durable=True,
        )

        settlement = await backplane.settle_client_tool_result(stream_id, call_id, payload)
        if settlement == "conflict":
            raise ConflictError(
                "Client tool call has already been settled or cancelled.",
                code="client_tool_already_settled",
            )
        return ClientToolCallbackReceipt(status="recorded", call_id=call_id)

    @audited_resource("chat.stream.client_tool_output", "chat_stream", "stream_id")
    async def relay_output(
        self,
        *,
        stream_id: str,
        call_id: str,
        principal: Principal,
        seq: int,
        stream: Literal["stdout", "stderr"],
        text: str,
    ) -> None:
        """Relay one bounded live stdout/stderr chunk as ``event:code_output``."""
        del seq  # stream-level monotonic seq comes from the backplane
        backplane, pending = await self._require_owned_pending(
            stream_id=stream_id,
            call_id=call_id,
            principal=principal,
            attempted_action="chat.stream.client_tool_output",
        )
        if pending.state != "running":
            raise ConflictError(
                "Client tool call is not running.",
                code="client_tool_not_running",
            )
        chunk_bytes = len(text.encode("utf-8"))
        if chunk_bytes > MAX_CLIENT_TOOL_OUTPUT_CHUNK_BYTES:
            raise ValidationError(
                "Output chunk exceeds the 64 KiB per-chunk limit.",
                code="output_chunk_too_large",
            )
        allowed = await backplane.reserve_client_tool_output_bytes(
            stream_id,
            call_id,
            chunk_bytes,
            max_total_bytes=MAX_CLIENT_TOOL_OUTPUT_TOTAL_BYTES,
        )
        if not allowed:
            raise ValidationError(
                "Cumulative output exceeds the 1 MiB per-call limit.",
                code="output_limit_exceeded",
            )
        envelope_seq = await backplane.next_stream_seq(stream_id)
        await backplane.publish(
            stream_id,
            envelopes.event(
                stream_id,
                envelope_seq,
                name="code_output",
                data={
                    "runId": pending.run_id,
                    "callId": call_id,
                    "stream": stream,
                    "text": text,
                },
            ),
        )


__all__ = ["ClientToolCallbackReceipt", "ClientToolCallbackService"]
