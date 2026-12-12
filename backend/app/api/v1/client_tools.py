"""Stateless REST callbacks for remote-to-local client tool execution (ADR-0045 §4.6).

Auto-discovered by ``app.api.v1`` (ADR-0008 §3) and mounted under ``/api/v1/chat``:

* ``POST /api/v1/chat/streams/{stream_id}/tool-results/{call_id}`` — validates
  stream ownership (``INV-1``/``INV-2``), ``args_hash``, sandbox floor, and
  single-use correlation; emits a content-free ``local_tool.result`` audit event;
  and wakes the awaiting :class:`~app.services.tools.client_bridge.ClientToolBridge`
  on any backend replica.
* ``POST /api/v1/chat/streams/{stream_id}/tool-results/{call_id}/output`` — relays
  a bounded live ``stdout``/``stderr`` chunk as ``event:code_output`` on the chat
  stream.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, Field, field_validator, model_validator

from app.api.deps import (
    AuditSinkFactory,
    BackplaneDep,
    CurrentTenant,
    CurrentUser,
    authenticated_denial_context,
    extract_request_id,
)
from app.core.errors import ValidationError
from app.domain.client_tools import (
    MAX_CLIENT_TOOL_RESULT_BYTES,
    ClientToolExecutionMeta,
    ClientToolResultPayload,
    LocalApprovalMode,
    LocalEvidenceItem,
    LocalSandboxMode,
    is_safe_relative_path,
)
from app.services.client_tool_callbacks import ClientToolCallbackService

router = APIRouter(prefix="/chat", tags=["chat"])


class LocalEvidenceRequest(BaseModel):
    """One local file excerpt returned by a verified ``local.fs.read``/``search`` call."""

    model_config = {"extra": "forbid"}

    workspace_root_id: str = Field(min_length=1, max_length=128)
    relative_path: str = Field(min_length=1, max_length=1024)
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    content_sha256: str = Field(min_length=1, max_length=128)
    snippet: str = Field(max_length=4096)

    @field_validator("relative_path")
    @classmethod
    def _validate_relative_path(cls, value: str) -> str:
        if not is_safe_relative_path(value):
            raise ValueError("relative_path must be workspace-relative without '..' or OS root.")
        return value

    @model_validator(mode="after")
    def _validate_lines(self) -> LocalEvidenceRequest:
        if self.line_end < self.line_start:
            raise ValueError("line_end must be greater than or equal to line_start.")
        return self

    def to_domain(self) -> LocalEvidenceItem:
        return LocalEvidenceItem(
            workspace_root_id=self.workspace_root_id,
            relative_path=self.relative_path,
            line_start=self.line_start,
            line_end=self.line_end,
            content_sha256=self.content_sha256,
            snippet=self.snippet,
        )


class ClientToolExecutionMetaRequest(BaseModel):
    """Host-reported execution metadata (content-free)."""

    model_config = {"extra": "forbid"}

    approval_mode_applied: LocalApprovalMode | None = None
    sandbox_mode_applied: LocalSandboxMode | None = None
    exit_code: int | None = None
    undo_token: str | None = Field(default=None, max_length=256)

    def to_domain(self) -> ClientToolExecutionMeta:
        return ClientToolExecutionMeta(
            approval_mode_applied=self.approval_mode_applied,
            sandbox_mode_applied=self.sandbox_mode_applied,
            exit_code=self.exit_code,
            undo_token=self.undo_token,
        )


class ClientToolResultRequest(BaseModel):
    """Body for ``POST /api/v1/chat/streams/{stream_id}/tool-results/{call_id}``."""

    model_config = {"extra": "forbid"}

    ok: bool
    args_hash: str = Field(min_length=64, max_length=64)
    result: dict[str, Any] | list[Any] | str | None = None
    local_evidence: list[LocalEvidenceRequest] = Field(default_factory=list, max_length=50)
    error_code: str | None = Field(default=None, max_length=128)
    error_message: str | None = Field(default=None, max_length=2000)
    duration_ms: int = Field(default=0, ge=0, le=3_600_000)
    truncated: bool = False
    execution_meta: ClientToolExecutionMetaRequest | None = None

    def to_domain(self) -> ClientToolResultPayload:
        return ClientToolResultPayload(
            ok=self.ok,
            args_hash=self.args_hash,
            result=self.result,
            local_evidence=tuple(item.to_domain() for item in self.local_evidence),
            error_code=self.error_code,
            error_message=self.error_message,
            duration_ms=self.duration_ms,
            truncated=self.truncated,
            execution_meta=(
                self.execution_meta.to_domain() if self.execution_meta is not None else None
            ),
        )


class ClientToolResultResponse(BaseModel):
    """Acknowledgement for ``POST .../tool-results/{call_id}``."""

    model_config = {"extra": "forbid"}

    status: Literal["recorded"]
    call_id: str


class ClientToolOutputRequest(BaseModel):
    """Body for ``POST /api/v1/chat/streams/{stream_id}/tool-results/{call_id}/output``."""

    model_config = {"extra": "forbid"}

    seq: int = Field(ge=0)
    stream: Literal["stdout", "stderr"]
    text: str


def _build_callback_service(
    *,
    request: Request,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    backplane: BackplaneDep,
    make_audit_sink: AuditSinkFactory,
) -> ClientToolCallbackService:
    request_id = extract_request_id(request) or "unknown"
    source_ip = request.client.host if request.client else "unknown"
    return ClientToolCallbackService(
        backplane=backplane,
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
        ),
        request_id=request_id,
        source_ip=source_ip,
    )


@router.post(
    "/streams/{stream_id}/tool-results/{call_id}",
    response_model=ClientToolResultResponse,
)
async def submit_client_tool_result(
    stream_id: str,
    call_id: str,
    body: ClientToolResultRequest,
    request: Request,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    backplane: BackplaneDep,
    make_audit_sink: AuditSinkFactory,
) -> ClientToolResultResponse:
    """Record the terminal result for an in-flight client-executed tool call."""
    raw_body = await request.body()
    if len(raw_body) > MAX_CLIENT_TOOL_RESULT_BYTES:
        raise ValidationError(
            "Client tool result payload exceeds the 512 KiB size limit.",
            code="payload_too_large",
        )
    service = _build_callback_service(
        request=request,
        principal=principal,
        tenant_id=tenant_id,
        backplane=backplane,
        make_audit_sink=make_audit_sink,
    )
    receipt = await service.submit_result(
        stream_id=stream_id,
        call_id=call_id,
        principal=principal,
        payload=body.to_domain(),
    )
    return ClientToolResultResponse(status=receipt.status, call_id=receipt.call_id)


@router.post(
    "/streams/{stream_id}/tool-results/{call_id}/output",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def relay_client_tool_output(
    stream_id: str,
    call_id: str,
    body: ClientToolOutputRequest,
    request: Request,
    response: Response,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    backplane: BackplaneDep,
    make_audit_sink: AuditSinkFactory,
) -> Response:
    """Relay one live stdout/stderr chunk as ``event:code_output`` on the stream."""
    service = _build_callback_service(
        request=request,
        principal=principal,
        tenant_id=tenant_id,
        backplane=backplane,
        make_audit_sink=make_audit_sink,
    )
    await service.relay_output(
        stream_id=stream_id,
        call_id=call_id,
        principal=principal,
        seq=body.seq,
        stream=body.stream,
        text=body.text,
    )
    response.status_code = status.HTTP_204_NO_CONTENT
    return response
