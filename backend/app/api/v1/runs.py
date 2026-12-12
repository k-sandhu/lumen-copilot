"""Runs routes — the run inbox (list) + run detail (ADR-0015 §8, issue #235).

Contract-first: shapes match the **frozen** ``contracts/openapi.yaml`` ``/runs*``
surface (``GET /runs`` → ``RunList``; ``GET /runs/{runId}`` → ``Run``). This module
exposes a module-level ``router`` and is **auto-discovered** (``api/v1/__init__.py``
scans for it) — no edit to the aggregator.

Routers validate in → call **one** service → shape out (ADR-0004): all
orchestration (ownership/tenancy enforcement, the cursor codec, transcript +
citation hydration) lives in ``services.runs_service``; this layer only
(de)serialises.

**Tenancy + ownership (spec 0004 §2.1/§2.2, INV-1/INV-2).** A cross-tenant /
non-owned run id is reported as **404** (existence non-disclosure): the service
raises ``NotFoundError``, mapped by the global handler. Read-only — runs are
created by the scheduler (#236) / run-now, executed by the Celery task (#235), never
by these routes. **Live attach:** to watch an in-progress run, connect the existing
chat WebSocket with the run's ``id`` as the ``streamId`` (ADR-0015 §3) — no new
wire shape here.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, status
from pydantic import BaseModel

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    authenticated_denial_context,
)
from app.db.repositories import CitationView
from app.domain.entities import Run, RunStatus, RunStep, RunTrigger
from app.domain.tool_step_detail import ToolPayloadDetail, ToolStepDetail, ToolStepReference
from app.services.runs_service import (
    RunControlResult,
    RunDetail,
    RunPage,
    RunsControlService,
    RunsReadService,
)
from app.tasks.run_assistant import enqueue_run

router = APIRouter(prefix="/runs", tags=["runs"])


# --- Wire models (mirror contracts/openapi.yaml) ---------------------------


class RunErrorResponse(BaseModel):
    """``#/components/schemas/RunError`` — a typed failure / escalation reason."""

    model_config = {"extra": "forbid"}

    code: str
    message: str


class ToolPayloadDetailResponse(BaseModel):
    """``#/components/schemas/ToolPayloadDetail`` — bounded, redacted tool I/O (#599)."""

    model_config = {"extra": "forbid"}

    state: str
    data: dict[str, object] | None = None
    summary: str | None = None
    redacted: bool
    redacted_fields: list[str] | None = None
    truncated: bool
    original_bytes: int | None = None
    retained_bytes: int | None = None


class ToolStepReferenceResponse(BaseModel):
    """``#/components/schemas/ToolStepReference`` — typed artifact/code-run link (#599)."""

    model_config = {"extra": "forbid"}

    kind: str
    id: str
    label: str | None = None


class ToolStepDetailResponse(BaseModel):
    """``#/components/schemas/ToolStepDetail`` — typed tool step inspection contract (#599)."""

    model_config = {"extra": "forbid"}

    tool: str
    call_id: str | None = None
    phase: str
    status: str
    duration_ms: int | None = None
    risk_tier: str | None = None
    requires_approval: bool | None = None
    hit_count: int | None = None
    error: str | None = None
    denied_reason: str | None = None
    summary: str | None = None
    arguments: ToolPayloadDetailResponse | None = None
    result: ToolPayloadDetailResponse | None = None
    references: list[ToolStepReferenceResponse] | None = None


class RunStepResponse(BaseModel):
    """``#/components/schemas/RunStep`` — one ordered transcript step."""

    model_config = {"extra": "forbid"}

    seq: int
    kind: str
    payload: dict[str, object] | None = None
    tool_detail: ToolStepDetailResponse | None = None
    created_at: datetime


class CitationResponse(BaseModel):
    """``#/components/schemas/Citation`` — a grounded passage reference (INV-3)."""

    model_config = {"extra": "forbid"}

    id: UUID
    document_id: UUID
    document_name: str
    chunk_id: UUID
    snippet: str
    char_start: int
    char_end: int
    time_start_ms: int | None = None
    time_end_ms: int | None = None
    transcript_segment_id: UUID | None = None
    speaker_id: str | None = None
    speaker_name: str | None = None
    score: float | None = None
    #: True when the caller may no longer retrieve the cited document (#558), in
    #: which case `snippet` and `document_name` are empty. The row is kept so a
    #: settled claim's provenance stays visible instead of silently disappearing.
    #: Mirrors the chat transcript's field — both project the SAME contract
    #: schema (`#/components/schemas/Citation`), and a parity test pins them.
    redacted: bool = False
    handle: str | None = None


class RunResponse(BaseModel):
    """``#/components/schemas/Run`` — a run record (list item or full detail)."""

    model_config = {"extra": "forbid"}

    id: UUID
    schedule_id: UUID | None = None
    assistant_id: UUID
    assistant_version_id: UUID | None = None
    trigger: RunTrigger
    status: RunStatus
    inputs: dict[str, object] | None = None
    summary: str | None = None
    message_id: UUID | None = None
    steps: list[RunStepResponse] | None = None
    citations: list[CitationResponse] | None = None
    outputs: dict[str, object] | None = None
    error: RunErrorResponse | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime


class RunListResponse(BaseModel):
    """``#/components/schemas/RunList``."""

    model_config = {"extra": "forbid"}

    items: list[RunResponse]
    next_cursor: str | None = None


class RunRerouteRequest(BaseModel):
    """``#/components/schemas/RunReroute`` — reassign an escalated run to another owner."""

    model_config = {"extra": "forbid"}

    to_owner_id: UUID


# --- Serialisation helpers --------------------------------------------------


def _tool_payload_to_response(detail: ToolPayloadDetail) -> ToolPayloadDetailResponse:
    return ToolPayloadDetailResponse(
        state=detail.state.value,
        data=detail.data,
        summary=detail.summary,
        redacted=detail.redacted,
        redacted_fields=list(detail.redacted_fields) if detail.redacted_fields else None,
        truncated=detail.truncated,
        original_bytes=detail.original_bytes,
        retained_bytes=detail.retained_bytes,
    )


def _tool_ref_to_response(ref: ToolStepReference) -> ToolStepReferenceResponse:
    return ToolStepReferenceResponse(kind=ref.kind, id=ref.id, label=ref.label)


def _tool_detail_to_response(detail: ToolStepDetail) -> ToolStepDetailResponse:
    return ToolStepDetailResponse(
        tool=detail.tool,
        call_id=detail.call_id,
        phase=detail.phase.value,
        status=detail.status.value,
        duration_ms=detail.duration_ms,
        risk_tier=detail.risk_tier,
        requires_approval=detail.requires_approval,
        hit_count=detail.hit_count,
        error=detail.error,
        denied_reason=detail.denied_reason,
        summary=detail.summary,
        arguments=(
            _tool_payload_to_response(detail.arguments) if detail.arguments is not None else None
        ),
        result=_tool_payload_to_response(detail.result) if detail.result is not None else None,
        references=(
            [_tool_ref_to_response(r) for r in detail.references] if detail.references else None
        ),
    )


def _step_to_response(
    step: RunStep,
    *,
    tool_detail: ToolStepDetail | None = None,
) -> RunStepResponse:
    return RunStepResponse(
        seq=step.seq,
        kind=step.kind.value,
        payload=step.payload,
        tool_detail=_tool_detail_to_response(tool_detail) if tool_detail is not None else None,
        created_at=step.created_at,
    )


def _citation_to_response(view: CitationView) -> CitationResponse:
    disclose_media = not view.redacted
    return CitationResponse(
        id=view.id,
        document_id=view.document_id,
        document_name=view.document_name,
        chunk_id=view.chunk_id,
        snippet=view.snippet,
        char_start=view.char_start,
        char_end=view.char_end,
        time_start_ms=view.time_start_ms if disclose_media else None,
        time_end_ms=view.time_end_ms if disclose_media else None,
        transcript_segment_id=view.transcript_segment_id if disclose_media else None,
        speaker_id=view.speaker_id if disclose_media else None,
        speaker_name=view.speaker_name if disclose_media else None,
        score=view.score,
        redacted=view.redacted,
        handle=view.handle,
    )


def _run_to_response(
    run: Run,
    *,
    steps: list[RunStep] | None = None,
    citations: list[CitationView] | None = None,
    tool_details: dict[int, ToolStepDetail] | None = None,
) -> RunResponse:
    """Project a run to the wire; ``steps``/``citations`` present only on the detail.

    The list view omits the transcript + citations (empty on ``/runs``, present on
    ``/runs/{id}`` — the frozen contract), so the inbox is cheap.
    """
    return RunResponse(
        id=run.id,
        schedule_id=run.schedule_id,
        assistant_id=run.assistant_id,
        assistant_version_id=run.assistant_version_id,
        trigger=run.trigger,
        status=run.status,
        inputs=run.inputs or None,
        summary=run.summary,
        message_id=run.message_id,
        steps=(
            [
                _step_to_response(s, tool_detail=(tool_details or {}).get(s.seq))
                for s in steps
            ]
            if steps is not None
            else None
        ),
        citations=(
            [_citation_to_response(c) for c in citations] if citations is not None else None
        ),
        error=(
            RunErrorResponse(code=run.error.code, message=run.error.message)
            if run.error is not None
            else None
        ),
        started_at=run.started_at,
        finished_at=run.finished_at,
        created_at=run.created_at,
    )


def _list_to_response(page: RunPage) -> RunListResponse:
    return RunListResponse(
        items=[_run_to_response(r) for r in page.items],
        next_cursor=page.next_cursor,
    )


def _detail_to_response(detail: RunDetail) -> RunResponse:
    return _run_to_response(
        detail.run,
        steps=detail.steps,
        citations=detail.citations,
        tool_details=detail.tool_details,
    )


def _build_service(
    *,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    request: Request,
) -> RunsReadService:
    """Assemble the read service with trusted request and audit context.

    Detail reads audit both permission withholding (#558) and a non-visible run
    denial (#579). The list route reuses the same constructor even though it has
    no direct-resource denial of its own.
    """
    return RunsReadService(
        session,
        tenant_id=tenant_id,
        owner_id=principal.user_id,
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
        ),
    )


def _build_control_service(
    *,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    request: Request,
) -> RunsControlService:
    """Assemble the escalation-handoff service from the identity + audit seams (#239)."""
    return RunsControlService(
        session,
        tenant_id=tenant_id,
        owner_id=principal.user_id,
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
        ),
    )


def _control_to_response(result: RunControlResult) -> RunResponse:
    """Project the post-action run to the wire (no transcript — the list-item shape)."""
    return _run_to_response(result.run)


# --- Routes -----------------------------------------------------------------


@router.get("", response_model=RunListResponse, response_model_exclude_none=True)
async def list_runs(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    assistant_id: Annotated[UUID | None, Query()] = None,
    schedule_id: Annotated[UUID | None, Query()] = None,
    status_filter: Annotated[RunStatus | None, Query(alias="status")] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> RunListResponse:
    """The run inbox — list the caller's runs (newest first), filterable (ADR-0015 §8)."""
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    page = await service.list_(
        cursor=cursor,
        limit=limit,
        assistant_id=assistant_id,
        schedule_id=schedule_id,
        status=status_filter,
    )
    return _list_to_response(page)


@router.get("/{run_id}", response_model=RunResponse, response_model_exclude_none=True)
async def get_run(
    run_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> RunResponse:
    """Run detail — status, inputs, transcript, citations, error; not visible → 404."""
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    detail = await service.get(run_id)
    # This read AUDITS when it withholds evidence the caller may no longer see
    # (#558). `AuditSink.emit` flushes but does not commit — the caller owns the
    # transaction — so an audited read must close its own or the row rolls back
    # with the request-scoped session (the #554 review's finding, on the
    # sibling surface).
    await session.commit()
    return _detail_to_response(detail)


# --- Escalation handoff: resume / cancel / reroute (E7-5, #239) -------------
# Owner-scoped human actions on an escalated run. Each: validate in → one service
# call → shape out; the router commits and (for resume/reroute) enqueues the run task
# after-commit (the run-now pattern) so a broker outage never rolls back the requeue.


@router.post(
    "/{run_id}/resume",
    response_model=RunResponse,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def resume_run(
    run_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> RunResponse:
    """Resume an escalated run (re-enqueue). Not escalated → 409; not visible → 404."""
    service = _build_control_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    result = await service.resume(run_id)
    await session.commit()
    if result.requeued:
        enqueue_run(result.run.id, tenant_id)
    return _control_to_response(result)


@router.post(
    "/{run_id}/cancel",
    response_model=RunResponse,
    response_model_exclude_none=True,
)
async def cancel_run(
    run_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> RunResponse:
    """Cancel an escalated run (close it). Not escalated → 409; not visible → 404."""
    service = _build_control_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    result = await service.cancel(run_id)
    await session.commit()
    return _control_to_response(result)


@router.post(
    "/{run_id}/reroute",
    response_model=RunResponse,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def reroute_run(
    run_id: UUID,
    body: RunRerouteRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
) -> RunResponse:
    """Reroute an escalated run to another owner + re-enqueue. Bad target → 404/422."""
    service = _build_control_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        request=request,
    )
    result = await service.reroute(run_id, to_owner_id=body.to_owner_id)
    await session.commit()
    if result.requeued:
        enqueue_run(result.run.id, tenant_id)
    return _control_to_response(result)
