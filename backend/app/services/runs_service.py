"""Headless agent-run use-cases — enqueue, execute, and read run records (ADR-0015, #235).

The orchestration layer for the ``/runs`` surface **and** the headless execution
path (ADR-0004: ``services/`` compose adapters; routers call one service, the
Celery task calls the execution core). Three concerns live here:

* **Enqueue** (:func:`enqueue_manual_run`) — the ``run-now`` / manual-trigger entry
  point: create a ``queued`` :class:`~app.domain.entities.Run` pinned to the
  assistant's current published version, then enqueue the Celery task. Used later
  by the scheduler (#236) run-now and the assistant test harness (#215).
* **Execute** (:func:`execute_run`) — the headless runtime core the Celery task
  drives under ``tenant_session_scope``: load the run + assistant (+ pinned
  version), inject the assistant config (tool allow-list via the registry,
  knowledge scope), run the **shared chat runtime** against a
  :class:`~app.services.run_sink.RunTranscriptSink` (no socket present), persist the
  transcript + summary + terminal status, and audit ``run.started``/``run.finished``
  (INV-6). The runtime's ``Principal`` is the run **owner**, so ``retrieval/`` admits
  exactly what that user could retrieve interactively — a headless run can never
  read what its runner can't (INV-2, the load-bearing property of the epic). A crash
  writes ``failed`` with a typed error, never a stuck ``running`` (ADR-0015 §5).
* **Read** (:class:`RunsReadService`) — the ``GET /runs`` inbox + ``GET /runs/{id}``
  detail, owner- and tenant-scoped (a cross-tenant / non-owned run id → 404,
  existence non-disclosure, INV-1/INV-2), with the transcript + grounded citations
  hydrated on the detail.

**Tenancy + ownership (spec 0004 §2.1/§2.2, INV-1/INV-2 — deny by default).** Every
read is scoped to the caller's tenant (the repository) *and* ownership (this
service). The ``tenant_id``/``owner_id`` come from the resolved principal, never
request input.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.principal import Principal
from app.core.config import Settings, get_settings
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.db.repositories import (
    AssistantRepository,
    AssistantVersionRepository,
    AuditEventRepository,
    ChatSessionRepository,
    CitationRepository,
    CitationView,
    GroupRepository,
    MessageRepository,
    RunRepository,
    RunStepRepository,
    UserRepository,
)
from app.db.session import tenant_session_scope
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import (
    AssistantStatus,
    AuditOutcome,
    Run,
    RunError,
    RunStatus,
    RunStep,
    RunStepKind,
    RunTrigger,
    ScheduleDelivery,
)
from app.domain.escalation import classify_terminal, is_transient, normalize_reason
from app.llm import LLMGateway
from app.observability import observe_headless_run
from app.retrieval.permissions import AllowSet
from app.services.assistant_runtime import AssistantRunConfig, assemble_run_config
from app.services.audit import AuditSink, PermissionDeniedContext, audited_resource
from app.services.chat_composition import ChatCompositionOptions, build_chat_runtime
from app.services.chat_runtime import ChatRuntime
from app.services.citation_access import audit_withholding, resolve_permitted_documents
from app.services.models_service import is_allowed_model
from app.services.run_delivery_service import deliver_run
from app.services.run_sink import RunTranscriptSink

log = get_logger(__name__)

_MIN_LIMIT = 1
_MAX_LIMIT = 100
_DEFAULT_LIMIT = 20

_RUN_CURSOR_PREFIX = "run:"


class TransientRunRetry(Exception):
    """A run hit a transient dependency fault and should be re-driven (ADR-0015 §5, AC-3).

    Raised by :func:`execute_run` when the run's outcome is a **transient** fault (a
    briefly-unavailable model/db/storage) and the retry budget is not yet exhausted.
    The run has been reset to ``queued`` (not made terminal), so the Celery wrapper
    reschedules it after ``backoff_seconds``. Its retained ``started_at`` scopes
    publication-failure recovery and keeps a lost handoff eligible for reaping.
    On retry exhaustion the fold writes a queryable ``failed`` terminal instead of
    raising this. Not an :class:`~app.core.errors.AppError`: it never surfaces on an
    HTTP path, only inside the worker.
    """

    def __init__(
        self, *, attempt: int, backoff_seconds: int, error: RunError, started_at: datetime
    ) -> None:
        super().__init__(f"transient run fault (attempt {attempt}): {error.code}")
        self.attempt = attempt
        self.backoff_seconds = backoff_seconds
        self.error = error
        self.started_at = started_at


# --- Cursor codec (opaque; carries the boundary row id) ---------------------


def _encode_cursor(row_id: UUID) -> str:
    raw = f"{_RUN_CURSOR_PREFIX}{row_id}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: str) -> UUID:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise ValidationError("Invalid pagination cursor.", code="invalid_cursor") from exc
    if not raw.startswith(_RUN_CURSOR_PREFIX):
        raise ValidationError("Invalid pagination cursor.", code="invalid_cursor")
    try:
        return UUID(raw[len(_RUN_CURSOR_PREFIX) :])
    except ValueError as exc:
        raise ValidationError("Invalid pagination cursor.", code="invalid_cursor") from exc


def _clamp_limit(limit: int | None) -> int:
    if limit is None:
        return _DEFAULT_LIMIT
    return max(_MIN_LIMIT, min(_MAX_LIMIT, limit))


def _resolve_model(config_model: str | None, settings: Settings) -> str:
    """The model a headless run uses (fail-closed): the version's frozen model, else default.

    Mirrors the chat path's precedence: an assistant version's frozen ``model`` wins
    when it is still a registry id; otherwise the server default. A model that has
    since left the registry never strands a run (fail-closed on availability, never
    on permission — the retrieval filter still runs as the owner).
    """
    if config_model is not None and is_allowed_model(config_model, settings):
        return config_model
    for m in settings.chat_model_registry:
        if m.is_default:
            return m.id
    return settings.chat_model_registry[0].id  # pragma: no cover — validator guarantees a default


# --- Read views -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RunPage:
    """One page of runs (newest first) + the opaque cursor for the next page."""

    items: list[Run]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class RunDetail:
    """A run + its ordered transcript + grounded citations (contract ``Run`` detail)."""

    run: Run
    steps: list[RunStep]
    citations: list[CitationView]


# --- Enqueue (manual trigger / run-now) -------------------------------------


@audited_resource("run.enqueue", "assistant", "assistant_id")
async def enqueue_manual_run(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    owner_id: UUID,
    assistant_id: UUID,
    denials: PermissionDeniedContext,
    inputs: dict[str, object] | None = None,
    trigger: RunTrigger = RunTrigger.MANUAL,
    schedule_id: UUID | None = None,
    delivery_snapshot: ScheduleDelivery | None = None,
) -> Run:
    """Create a ``queued`` run for an assistant, then enqueue its task (ADR-0015 §4).

    The ``run-now`` entry point (reused by the scheduler #236 run-now + a fire, and
    the test harness #215). Resolves the assistant owner-scoped (cross-tenant /
    non-owned → 404, INV-1/INV-2); requires it **published** with a pinned head
    version (else 422, INV-8 — a run must be reproducible against a frozen version;
    a **disabled** assistant is not ``PUBLISHED`` so it is rejected here too — the
    "a disabled/unauthorized assistant cannot be run" negative). Snapshots the
    ``inputs`` and pins ``assistant_version_id``. ``trigger`` distinguishes a
    ``manual`` run-now from a ``schedule`` fire; ``schedule_id`` links a fired run to
    its schedule. The Celery enqueue is **after-commit** by the caller so the
    request returns immediately and a broker outage never rolls back the queued run.
    ``denials.actor`` is the principal that initiated this enqueue attempt: an API
    request supplies its user, while a scheduler fire supplies ``system``. It is
    intentionally independent from ``owner_id``, which remains the execution
    principal if a run is successfully created.

    Returns the created run; the caller enqueues ``run_assistant(run.id)`` once the
    row is durable (mirroring ``enqueue_ingestion``).
    """
    denials.assert_tenant(tenant_id)
    if not denials.actor.is_system:
        # The initiator is tenant-bound by context construction. The execution
        # owner may differ for an admin run-now on behalf of a schedule owner.
        denials.require_user()
    assistant = await AssistantRepository(session, tenant_id).get(assistant_id)
    if assistant is None or assistant.owner_id != owner_id:
        # Cross-tenant / non-owned → 404 (existence non-disclosure, INV-1/INV-2).
        await denials.emit(
            resource_type="assistant",
            resource_id=str(assistant_id),
            attempted_action="run.enqueue",
            reason="not_visible",
        )
        raise NotFoundError("Assistant not found.")
    if assistant.status is not AssistantStatus.PUBLISHED:
        raise ValidationError(
            "Only a published assistant can be run.", code="assistant_not_published"
        )
    head = await AssistantVersionRepository(session, tenant_id).get_head(assistant.id)
    if head is None:
        raise ValidationError(
            "The assistant has no published version to run.", code="assistant_not_published"
        )
    return await RunRepository(session, tenant_id).create(
        owner_id=owner_id,
        assistant_id=assistant.id,
        assistant_version_id=head.id,
        trigger=trigger,
        inputs=inputs,
        schedule_id=schedule_id,
        delivery_snapshot=delivery_snapshot,
    )


# --- Execute (the headless runtime core the Celery task drives) -------------


async def execute_run(
    run_id: UUID,
    tenant_id: UUID,
    *,
    settings: Settings | None = None,
    gateway: LLMGateway | None = None,
    sessionmaker: async_sessionmaker[AsyncSession] | None = None,
    request_id: str = "run-task",
    source_ip: str = "system",
    attempt: int = 0,
) -> RunStatus:
    """Execute one headless run end-to-end and persist its terminal outcome (ADR-0015 §4).

    The async core the Celery task drives (a thin sync wrapper). Runs under
    ``tenant_session_scope(tenant_id)`` so the whole run executes **as its tenant**
    with the RLS backstop armed (INV-1). Steps:

    1. Load the run (``queued``) + its assistant version; a run whose assistant was
       deleted (or is not ``queued``) short-circuits to ``failed`` — never a stuck
       ``running``.
    2. Reconstruct the run **owner** as the runtime :class:`Principal` (INV-2 — the
       retrieval filter admits exactly what that user could retrieve), audit
       ``run.started``, and mark the run ``running``.
    3. Create an internal chat session pinned to the assistant version (so the
       transcript's message + citations persist through the **shared** chain, INV-3),
       and drive the shared :class:`ChatRuntime` against a
       :class:`RunTranscriptSink` — no socket present. A live watcher would attach
       over the chat WS with the run id as the ``streamId`` (the run task itself does
       not dual-publish; the scheduler wires the tee when a watcher is present).
    4. Fold the sink's terminal into the run status: a **transient** dependency fault
       with retry budget left (``attempt < run_max_retries``) resets the run to
       ``queued`` and raises :class:`TransientRunRetry` so the Celery task re-drives it
       with backoff (AC-3 — never a silent drop); otherwise ``done`` → ``succeeded`` +
       summary, and a failure routes to ``escalated`` (a human should handle it, E7-5)
       or ``failed`` (exhausted transient / internal). Persist the transcript and audit
       ``run.finished`` (+ ``run.escalated`` when escalated).

    ``attempt`` is the 0-based retry count the Celery wrapper threads through (from
    ``self.request.retries``); it drives the transient-retry budget only.

    Any unexpected exception marks the run ``failed`` with a typed, opaque error and
    audits ``run.finished`` — **a run never ends in silence** (ADR-0015 §5). Returns
    the terminal :class:`RunStatus` (or raises :class:`TransientRunRetry` to retry).
    """
    settings = settings or get_settings()
    gateway = gateway or LLMGateway(settings)
    factory = sessionmaker

    def _sessionmaker() -> async_sessionmaker[AsyncSession]:
        # Lazy so the shared engine (used by ``tenant_session_scope``) is the one the
        # runtime writes through; injectable for the offline tests.
        if factory is not None:
            return factory
        from app.db.session import get_sessionmaker

        return get_sessionmaker()

    # --- Phase 1: claim the run + resolve the principal/config (own txn). ----
    async with tenant_session_scope(tenant_id) as session:
        runs = RunRepository(session, tenant_id)
        run = await runs.get(run_id)
        if run is None:
            # The run was deleted / never existed in this tenant — idempotent no-op.
            return RunStatus.FAILED
        if run.status is not RunStatus.QUEUED:
            # Already claimed (a duplicate delivery) — do not re-run; report its state.
            return run.status

        started_at = datetime.now(UTC)
        deadline = run_queue_deadline(run, settings.run_queue_timeout_seconds)
        if deadline is not None and started_at >= deadline:
            expired = await expire_manual_queue(
                session, run, now=started_at, timeout_seconds=settings.run_queue_timeout_seconds
            )
            return expired.status if expired else await runs.get_status(run.id) or RunStatus.FAILED

        # Claim before any execution side effects, including preflight failure audits.
        if run.started_at is not None:
            # The timestamp fences retry publication recovery. A coarse or
            # regressing clock must not give two claims the same identity.
            started_at = max(
                started_at, run.started_at.replace(tzinfo=UTC) + timedelta(microseconds=1)
            )
        claimed = await runs.mark_running(
            run.id, started_at=started_at, expected_started_at=run.started_at
        )
        if claimed is None:
            return await runs.get_status(run.id) or RunStatus.FAILED
        # A queued retry keeps the previous claim timestamp and chat identity.
        # Explicit owner controls clear that timestamp to start a new execution.
        reuse_session = run.started_at is not None and run.session_id is not None
        run = claimed
        audit = AuditSink(AuditEventRepository(session, tenant_id))
        principal = await _load_owner_principal(session, tenant_id, run.owner_id)
        config = await _load_run_config(session, tenant_id, run.assistant_version_id)
        if principal is None or config is None:
            reason = "owner_missing" if principal is None else "version_missing"
            await _fail_run(
                runs,
                audit,
                run,
                RunError(code=reason, message="The run's owner or pinned version is unavailable."),
                session=session,
                tenant_id=tenant_id,
                request_id=request_id,
                source_ip=source_ip,
            )
            return RunStatus.FAILED

        model = _resolve_model(config.model, settings)
        # Delivery retry counters are not execution identity: a delayed original
        # delivery can win a queued retry claim with attempt=0.
        if reuse_session:
            session_id = run.session_id
        else:
            chat_session = await ChatSessionRepository(session, tenant_id).create(
                owner_id=run.owner_id,
                model=model,
                title=f"run:{run.id}",
                assistant_id=run.assistant_id,
                assistant_version_id=run.assistant_version_id,
            )
            session_id = chat_session.id
            await runs.attach_session(run.id, session_id)
            await _audit_run(
                audit,
                action=AuditAction.RUN_STARTED,
                run=run,
                request_id=request_id,
                source_ip=source_ip,
                metadata={
                    "assistant_id": str(run.assistant_id),
                    "trigger": run.trigger.value,
                    "session_id": str(session_id),
                },
            )
    assert session_id is not None

    # --- Phase 2: run the shared runtime against the transcript sink. --------
    # Outside the claim txn: the runtime owns its own session (bound to the tenant
    # by ``ChatRuntime.run``'s ``bind_tenant``). No socket present — the sink captures
    # the stream. Any failure here is caught below and written as a terminal.
    question = _question_from_inputs(config, run.inputs)
    sink = RunTranscriptSink(stream_id=str(run.id))
    # The ONE composition in ``headless`` mode (#576): same model route /
    # fallback validation / context / MCP as interactive chat (a provider:
    # fallback must resolve exactly alike, #440), non-interactive (nobody
    # can answer ask_user, spec 0006), and — new in #576 — the sandbox and
    # artifact writer wired under the run owner's identity.
    runtime = build_chat_runtime(
        mode="headless",
        principal=principal,
        backplane=sink,
        settings=settings,
        sessionmaker=_sessionmaker(),
        gateway=gateway,
        request_id=request_id,
        source_ip=source_ip,
        options=ChatCompositionOptions(run_id=run.id, runtime_factory=ChatRuntime),
    )
    try:
        # The run's CHAIN span (ADR-0027) parents the turn's AGENT trace, so
        # Phoenix shows which run, assistant and trigger produced it.
        with observe_headless_run(
            run_id=run.id, assistant_id=run.assistant_id, trigger=run.trigger.value
        ) as span:
            ok = await runtime.run(
                stream_id=str(run.id),
                session_id=session_id,
                question=question,
                model=model,
                history=[],
                collection_ids=None,
                assistant_config=config,
            )
            if ok:
                span.ok()
            else:
                error = sink.outcome().error
                span.error(error.code if error is not None else "run_failed")
    except Exception as exc:  # noqa: BLE001 — a run never ends in silence
        # The runtime maps its own errors to a terminal ``error`` envelope, but an
        # error escaping it (or a defect here) must still write a terminal run
        # status in a fresh transaction (#578). If even that raises (e.g. the DB
        # is down), it propagates: the Celery wrapper retries the same ensure in
        # a fresh loop/engine, and the stale-run reaper is the final backstop.
        log.error("runs.execute_failed", run_id=str(run.id), error_type=type(exc).__name__)
        return await ensure_run_terminal_on_failure(
            run.id,
            tenant_id,
            error=RunError(code="internal_error", message="The run failed unexpectedly."),
            request_id=request_id,
            source_ip=source_ip,
        )

    # --- Phase 3: fold the terminal, persist the transcript, audit finish. ---
    # Wrapped (#578): ANY failure while persisting the outcome (an FK violation
    # on a rolled-back message was the original stuck-``running`` repro) rolls
    # that transaction back and falls through to a fresh-transaction terminal,
    # so the run can never be stranded in ``running`` by its own bookkeeping.
    # A transient re-drive signal is not a failure — it propagates untouched.
    try:
        return await _persist_run_outcome(
            run=run,
            tenant_id=tenant_id,
            settings=settings,
            sink=sink,
            session_id=session_id,
            attempt=attempt,
            request_id=request_id,
            source_ip=source_ip,
        )
    except TransientRunRetry:
        raise
    except Exception as exc:  # noqa: BLE001 — a run never ends in silence
        log.error("runs.persist_outcome_failed", run_id=str(run.id), error_type=type(exc).__name__)
        return await ensure_run_terminal_on_failure(
            run.id,
            tenant_id,
            error=RunError(code="internal_error", message="The run failed unexpectedly."),
            request_id=request_id,
            source_ip=source_ip,
        )


async def _persist_run_outcome(
    *,
    run: Run,
    tenant_id: UUID,
    settings: Settings,
    sink: RunTranscriptSink,
    session_id: UUID,
    attempt: int,
    request_id: str,
    source_ip: str,
) -> RunStatus:
    """Fold the sink outcome into the run's terminal + transcript + audit (Phase 3).

    Route a failure a human should handle (ambiguity / missing input / restricted
    data / an unrecoverable tool failure / an approval with no approver) to the
    ``escalated`` terminal rather than ``failed`` (E7-5, #239). Deny-by-default: a
    transient/internal failure stays ``failed`` so the retry policy can re-drive it
    before a human is paged. Either way the run reaches a queryable terminal — never
    a silent drop. Raises :class:`TransientRunRetry` for a re-drive, or propagates
    a persistence failure for the caller to terminalise in a fresh transaction.
    """
    outcome = sink.outcome()

    # A transient dependency fault with retry budget left is re-driven with backoff
    # BEFORE it ever reaches a terminal (AC-3): reset the run to ``queued`` and raise
    # so the Celery wrapper reschedules. Never a silent drop — on exhaustion the fold
    # below writes a terminal. Escalation-worthy failures are never transient, so they
    # escalate immediately (they never enter this branch).
    if is_transient(outcome.error) and attempt < settings.run_max_retries:
        async with tenant_session_scope(tenant_id) as session:
            requeued = RunRepository(session, tenant_id)
            reset = await requeued.mark_queued(
                run.id,
                expected_status=RunStatus.RUNNING,
                preserve_claim=True,
                expected_started_at=run.started_at,
            )
            if reset is None:
                return await requeued.get_status(run.id) or RunStatus.FAILED
        assert outcome.error is not None  # is_transient(None) is False
        assert reset.started_at is not None
        raise TransientRunRetry(
            attempt=attempt,
            backoff_seconds=settings.run_retry_backoff_seconds * (2**attempt),
            error=outcome.error,
            started_at=reset.started_at,
        )

    terminal_status = classify_terminal(outcome.status, outcome.error)
    async with tenant_session_scope(tenant_id) as session:
        runs = RunRepository(session, tenant_id)
        steps = RunStepRepository(session, tenant_id)
        audit = AuditSink(AuditEventRepository(session, tenant_id))
        current = await runs.get(run.id)
        if current is None:  # pragma: no cover — the run row cannot vanish mid-flight
            return terminal_status
        if current.is_terminal:
            # Already terminalised (e.g. the stale-run reaper failed this run
            # while the runtime was still finishing): exactly one terminal
            # wins — never overwrite it or duplicate steps/audit/delivery.
            return current.status
        # Link the assistant message only when it was actually persisted
        # (#578): the id rides the ``start`` envelope before the row exists,
        # and on a failure path the runtime rolls the message back — linking
        # that dangling id violates the FK and used to strand the run.
        linked_message_id: UUID | None = None
        candidate_message_id = sink.message_id()
        if terminal_status is RunStatus.SUCCEEDED:
            if candidate_message_id is None:
                raise RuntimeError("A completed run has no response message.")
            persisted = await MessageRepository(session, tenant_id).get(candidate_message_id)
            if persisted is None or persisted.session_id != session_id:
                raise RuntimeError("A completed run has no persisted response.")
            linked_message_id = candidate_message_id
        finished = await runs.mark_terminal(
            run.id,
            status=terminal_status,
            finished_at=datetime.now(UTC),
            summary=outcome.summary,
            message_id=linked_message_id,
            session_id=session_id,
            error=outcome.error,
            expected_status=RunStatus.RUNNING,
        )
        if finished is None:
            return await runs.get_status(run.id) or RunStatus.FAILED
        # The winning UPDATE holds the row lock until transcript + audit commit;
        # a losing worker writes no steps, finish audit, or deliveries.
        await sink.persist(runs=runs, steps=steps, run_id=run.id)
        await _audit_run(
            audit,
            action=AuditAction.RUN_FINISHED,
            run=current,
            request_id=request_id,
            source_ip=source_ip,
            metadata={
                "status": terminal_status.value,
                "session_id": str(session_id),
                **({"error_code": outcome.error.code} if outcome.error is not None else {}),
            },
        )
        if terminal_status is RunStatus.ESCALATED:
            # Notify the owner + trail the escalation. The run lands ``escalated`` in
            # the owner's inbox (delivered below, #238) with the blocking reason, and a
            # ``run.escalated`` event records that a human is now needed (INV-6).
            await _audit_run(
                audit,
                action=AuditAction.RUN_ESCALATED,
                run=current,
                request_id=request_id,
                source_ip=source_ip,
                metadata={
                    "session_id": str(session_id),
                    "reason": normalize_reason(outcome.error.code)
                    if outcome.error is not None
                    else "unknown",
                    **({"error_code": outcome.error.code} if outcome.error is not None else {}),
                },
            )
        # Deliver the completed run to the owner's in-app inbox / digest (#238) —
        # in the SAME txn so the delivery commits atomically with the terminal. A
        # delivery is never a silent drop (a produce failure writes a ``failed`` row).
        await _deliver_terminal_run(
            session,
            tenant_id=tenant_id,
            run=finished,
            audit=audit,
            request_id=request_id,
            source_ip=source_ip,
        )
    return terminal_status


async def ensure_run_terminal_on_failure(
    run_id: UUID,
    tenant_id: UUID,
    *,
    error: RunError,
    request_id: str = "run-task",
    source_ip: str = "system",
    retry_started_at: datetime | None = None,
) -> RunStatus:
    """Fail a claimed run in a fresh transaction, without overwriting a winner.

    Shared by the execution core and Celery wrapper. The atomic terminal CAS
    owns the finish audit and delivery; redelivery of a terminal run does nothing.
    A retry publication failure supplies its persisted ``retry_started_at``:
    only that queued claim can fail, never a newer claimant (even one queued
    again). A never-claimed queued run stays queued. Database unavailability can
    prevent this backstop too; the reaper retries abandoned claims/handoffs.
    """
    async with tenant_session_scope(tenant_id) as session:
        runs = RunRepository(session, tenant_id)
        failed = await runs.mark_terminal(
            run_id,
            status=RunStatus.FAILED,
            finished_at=datetime.now(UTC),
            error=error,
            expected_status=RunStatus.QUEUED if retry_started_at is not None else RunStatus.RUNNING,
            expected_started_at=retry_started_at,
        )
        if failed is None:
            return await runs.get_status(run_id) or RunStatus.FAILED
        audit = AuditSink(AuditEventRepository(session, tenant_id))
        await _audit_run(
            audit,
            action=AuditAction.RUN_FINISHED,
            run=failed,
            request_id=request_id,
            source_ip=source_ip,
            metadata={"status": RunStatus.FAILED.value, "error_code": error.code},
        )
        await _deliver_terminal_run(
            session,
            tenant_id=tenant_id,
            run=failed,
            audit=audit,
            request_id=request_id,
            source_ip=source_ip,
        )
    return RunStatus.FAILED


async def _deliver_terminal_run(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    run: Run,
    audit: AuditSink,
    request_id: str,
    source_ip: str,
) -> None:
    """Deliver after the terminal update; isolate delivery failures in a savepoint.

    Success commits atomically with the terminal. Even a failed database flush
    in delivery rolls back only the savepoint, retaining the terminal and its
    finish audit. A delivery outage must never strand a run or change its result.
    """
    try:
        async with session.begin_nested():
            await deliver_run(
                session,
                tenant_id=tenant_id,
                run=run,
                audit=audit,
                request_id=request_id,
                source_ip=source_ip,
            )
    except Exception as exc:  # noqa: BLE001 — preserve terminal + finish audit
        log.error("runs.delivery_failed", run_id=str(run.id), error_type=type(exc).__name__)


QUEUE_TIMEOUT_ERROR = RunError(
    code="queue_wait_timeout",
    message="No worker picked up this run before its deadline. Ask an administrator to check "
    "worker availability, then use Run now again.",
)


def run_queue_deadline(run: Run, timeout_seconds: int) -> datetime | None:
    """The pickup deadline for a manual schedule run's initial queue wait."""
    if (
        run.status is not RunStatus.QUEUED
        or run.trigger is not RunTrigger.MANUAL
        or (run.schedule_id is None and run.delivery_snapshot is None)
        or run.started_at is not None
        or run.session_id is not None
    ):
        return None
    # Postgres returns a timezone-aware value. Offline SQLite timestamps are UTC.
    created_at = run.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return created_at + timedelta(seconds=timeout_seconds)


async def expire_manual_queue(
    session: AsyncSession, run: Run, *, now: datetime, timeout_seconds: int
) -> Run | None:
    """Persist the timeout and its system audit in the caller's tenant transaction."""
    expired = await RunRepository(session, run.tenant_id).fail_expired_manual_queue(
        run.id,
        owner_id=run.owner_id,
        cutoff=now - timedelta(seconds=timeout_seconds),
        finished_at=now,
        error=QUEUE_TIMEOUT_ERROR,
    )
    if expired is None:
        return None
    audit = AuditSink(AuditEventRepository(session, run.tenant_id))
    request_id = f"run-queue-timeout:{run.id}"
    await audit.emit(
        action=AuditAction.RUN_FINISHED,
        actor=AuditActor.system(),
        resource_type="run",
        resource_id=str(run.id),
        outcome=AuditOutcome.ALLOWED,
        request_id=request_id,
        source_ip="system",
        metadata={"status": RunStatus.FAILED.value, "error_code": QUEUE_TIMEOUT_ERROR.code},
    )
    await _deliver_terminal_run(
        session,
        tenant_id=run.tenant_id,
        run=expired,
        audit=audit,
        request_id=request_id,
        source_ip="system",
    )
    return expired


#: The typed reason a stale-run reap records — safe, never vendor text (#578).
STALE_RUN_ERROR = RunError(
    code="stale_run_timeout",
    message="The run did not finish and was marked failed after exceeding the stale-run age limit.",
)


async def reap_stale_run(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    run_id: UUID,
    older_than: datetime,
    finished_at: datetime,
    request_id: str = "run-reaper",
    source_ip: str = "system",
) -> bool:
    """Fail one abandoned running attempt or queued retry handoff, exactly once.

    The atomic CAS (:meth:`RunRepository.fail_stale_running`) re-checks
    the running/claimed-queued predicate and age cutoff inside the ``UPDATE``, so a run
    that finished concurrently — or one a racing reaper already failed —
    loses and this is a no-op (``False``, no audit, no delivery). On a win,
    ``run.finished`` is audited (INV-6) and the failure is delivered to the
    owner's inbox in the same transaction. Returns whether this call reaped.
    The caller owns the transaction boundary (one tenant-scoped txn per run).
    """
    runs = RunRepository(session, tenant_id)
    reaped = await runs.fail_stale_running(
        run_id, older_than=older_than, finished_at=finished_at, error=STALE_RUN_ERROR
    )
    if reaped is None:
        return False
    audit = AuditSink(AuditEventRepository(session, tenant_id))
    await _audit_run(
        audit,
        action=AuditAction.RUN_FINISHED,
        run=reaped,
        request_id=request_id,
        source_ip=source_ip,
        metadata={
            "status": RunStatus.FAILED.value,
            "error_code": STALE_RUN_ERROR.code,
            "reason": "stale_claim",
            **(
                {"started_at": reaped.started_at.isoformat()}
                if reaped.started_at is not None
                else {}
            ),
        },
    )
    await _deliver_terminal_run(
        session,
        tenant_id=tenant_id,
        run=reaped,
        audit=audit,
        request_id=request_id,
        source_ip=source_ip,
    )
    return True


async def _fail_run(
    runs: RunRepository,
    audit: AuditSink,
    run: Run,
    error: RunError,
    *,
    session: AsyncSession | None = None,
    tenant_id: UUID | None = None,
    request_id: str = "run-task",
    source_ip: str = "system",
) -> None:
    """Write a run's ``failed`` terminal + audit ``run.finished`` (the crash-safe path).

    A failed run still reaches the owner: when the caller passes the ``session`` +
    ``tenant_id``, the failure is delivered to the owner's inbox (#238, AC-3 — a
    failed run is visible + retryable via the run detail, never a silent drop).
    """
    failed = await runs.mark_terminal(
        run.id,
        status=RunStatus.FAILED,
        finished_at=datetime.now(UTC),
        error=error,
        expected_status=RunStatus.RUNNING,
    )
    if failed is None:
        return
    await _audit_run(
        audit,
        action=AuditAction.RUN_FINISHED,
        run=run,
        request_id=request_id,
        source_ip=source_ip,
        metadata={"status": RunStatus.FAILED.value, "error_code": error.code},
    )
    if session is not None and tenant_id is not None:
        await _deliver_terminal_run(
            session,
            tenant_id=tenant_id,
            run=failed,
            audit=audit,
            request_id=request_id,
            source_ip=source_ip,
        )


async def _audit_run(
    audit: AuditSink,
    *,
    action: AuditAction,
    run: Run,
    request_id: str,
    source_ip: str,
    metadata: dict[str, object],
) -> None:
    """Emit a ``run.started``/``run.finished`` event (INV-6) — actor is the run owner.

    A scheduled/manual run acts **on the owner's behalf**, so the audited actor is
    the owner (not "system"): the trail shows *who* the run ran as, tagged with the
    trigger in metadata.
    """
    await audit.emit(
        action=action,
        actor=AuditActor.user(run.owner_id),
        resource_type="run",
        resource_id=str(run.id),
        outcome=AuditOutcome.ALLOWED,
        request_id=request_id,
        source_ip=source_ip,
        metadata=metadata,
    )


async def _load_owner_principal(
    session: AsyncSession, tenant_id: UUID, owner_id: UUID
) -> Principal | None:
    """Rebuild the run owner as the runtime :class:`Principal` (INV-2).

    The runtime executes **as** this principal, so ``retrieval/`` keys its permission
    filter off exactly the owner's identity + roles — a headless run inherits the
    owner's grants, never more. ``None`` if the owner was deprovisioned (the run's
    ``owner_id`` FK is ``SET NULL``-guarded; the run then fails reproducibly).
    """
    user = await UserRepository(session, tenant_id).get(owner_id)
    if user is None:
        return None
    return Principal.from_user(user)


async def _load_run_config(
    session: AsyncSession, tenant_id: UUID, assistant_version_id: UUID | None
) -> AssistantRunConfig | None:
    """Assemble the run config from the pinned assistant version (ADR-0015 §4).

    The version's frozen config → the three run inputs the shared runtime consumes
    (instructions → system prompt, tool_allowlist → the CC-A allowed set,
    knowledge_scope → the narrowing retrieval filter). ``None`` if the pinned version
    is gone (a run must execute against a frozen version to be reproducible).
    """
    if assistant_version_id is None:
        return None
    version = await AssistantVersionRepository(session, tenant_id).get(assistant_version_id)
    if version is None:
        return None
    return assemble_run_config(
        version.config, assistant_id=version.assistant_id, assistant_version_id=version.id
    )


def _question_from_inputs(config: AssistantRunConfig, inputs: dict[str, object]) -> str:
    """The prompt the run answers, from the snapshotted inputs (ADR-0015 §2).

    v1 reads an explicit ``prompt`` / ``question`` input if present; otherwise it
    falls back to a stable directive so a parameter-less schedule still runs its
    assistant's instructions (the persona-augmented system prompt carries the real
    task). Richer input-template rendering is the scheduler's concern (#236); this
    keeps the headless path working with or without inputs.
    """
    for key in ("prompt", "question", "query"):
        value = inputs.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "Run this assistant and produce its scheduled report."


# --- Read service (GET /runs list + GET /runs/{id} detail) ------------------


def _step_document_id(step: RunStep) -> UUID | None:
    """The document a persisted citation step refers to, if it is one.

    ``run_steps.payload`` is the raw WS envelope ``data`` (``run_sink.persist``), so a
    citation step carries ``documentId``/``snippet``/``documentName`` verbatim. Parsed
    defensively: a payload that does not look like a citation is simply not one, and a
    malformed id must not crash a transcript read.
    """
    if step.kind is not RunStepKind.CITATION or not isinstance(step.payload, dict):
        return None
    raw = step.payload.get("documentId")
    if not isinstance(raw, str):
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


def _redact_step(step: RunStep, permitted: set[UUID]) -> RunStep:
    """Blank a citation step's disclosing fields when the reader lost access (#554).

    The durable transcript re-serves the passage independently of ``RunDetail.citations``
    — ``GET /runs/{id}`` returns every step payload raw — so redacting the citation list
    alone would leave the identical text one field away in the same response.

    Structure is preserved (the step, its kind, its ordering) for the same reason the
    chat transcript keeps the citation shell: a settled answer really was grounded, and
    erasing the evidence of that is its own kind of dishonesty.
    """
    document_id = _step_document_id(step)
    if document_id is None or document_id in permitted:
        return step
    payload = dict(step.payload)
    for field in ("snippet", "documentName", "text"):
        if field in payload:
            payload[field] = ""
    payload["redacted"] = True
    return replace(step, payload=payload)


class RunsReadService:
    """List the caller's runs + read one run's detail, owner- and tenant-scoped (#235).

    Constructed per-request with the session + the resolved ``tenant_id`` /
    ``owner_id`` (from the token, never request input). The repository enforces
    tenancy (INV-1); this service enforces the owner rule — a run in another tenant
    or owned by another user is **404** (existence non-disclosure), never 403.
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        owner_id: UUID,
        audit: AuditSink,
        denials: PermissionDeniedContext,
    ) -> None:
        self._session = session
        self._runs = RunRepository(session, tenant_id)
        self._steps = RunStepRepository(session, tenant_id)
        self._citations = CitationRepository(session, tenant_id)
        self._groups = GroupRepository(session, tenant_id)
        self._tenant_id = tenant_id
        self._owner_id = owner_id
        self._allow_set: AllowSet | None = None
        self._audit = audit
        denials.assert_user(tenant_id, owner_id)
        self._denials = denials
        self._request_id = denials.request_id
        self._source_ip = denials.source_ip

    async def list_(
        self,
        *,
        cursor: str | None,
        limit: int | None,
        assistant_id: UUID | None = None,
        schedule_id: UUID | None = None,
        status: RunStatus | None = None,
    ) -> RunPage:
        """A keyset page of the caller's own runs (newest first), with the frozen filters."""
        page_size = _clamp_limit(limit)
        after_id = _decode_cursor(cursor) if cursor else None
        rows = await self._runs.list_for_owner_page(
            self._owner_id,
            limit=page_size + 1,
            after_id=after_id,
            assistant_id=assistant_id,
            schedule_id=schedule_id,
            status=status,
        )
        has_more = len(rows) > page_size
        page = rows[:page_size]
        next_cursor = _encode_cursor(page[-1].id) if has_more and page else None
        return RunPage(items=page, next_cursor=next_cursor)

    @audited_resource("run.read", "run", "run_id")
    async def get(self, run_id: UUID) -> RunDetail:
        """The full run detail (transcript + grounded citations); not visible → 404.

        Owner-scoped (INV-1/INV-2): a cross-tenant / non-owned run id is 404, so the
        surface never reveals that a foreign run exists. The transcript comes from
        ``run_steps`` (the durable envelope stream) and the grounded citations from
        the run's assistant message (the shared citation chain, INV-3).
        """
        run = await self._runs.get(run_id)
        if run is not None and run.owner_id == self._owner_id:
            now = datetime.now(UTC)
            timeout_seconds = get_settings().run_queue_timeout_seconds
            deadline = run_queue_deadline(run, timeout_seconds)
            if deadline is not None and now >= deadline:
                expired = await expire_manual_queue(
                    self._session, run, now=now, timeout_seconds=timeout_seconds
                )
                run = expired or await self._runs.get(run_id)
        if run is None or run.owner_id != self._owner_id:
            await self._denials.emit(
                resource_type="run",
                resource_id=str(run_id),
                attempted_action="run.read",
                reason="not_visible",
            )
            raise NotFoundError("Run not found.")
        steps = await self._steps.list_for_run(run.id)
        citations: list[CitationView] = []
        if run.message_id is not None:
            citations = await self._citations.list_for_message_hydrated(run.message_id)
        # INV-2 on the READ, exactly as the chat transcript does (#536). The
        # hydration join is tenant-scoped only, so a grant revoked after the run
        # finished would otherwise keep serving the passage here forever — and this
        # surface has TWO copies of it, the citation list and the durable step
        # transcript, so redacting one alone would be decorative.
        requested = self._cited_document_ids(citations, steps)
        permitted = await self._permitted_documents(citations, steps)
        citations = [c if c.document_id in permitted else c.redact() for c in citations]
        redacted_steps = [_redact_step(step, permitted) for step in steps]
        # INV-6: a read that withheld content is a permission-relevant event, and
        # both copies count — a step blanked without its citation still withheld
        # something. Counts only; the trail never carries what it just withheld.
        # The ROUTE commits: `AuditSink.emit` flushes but does not commit.
        withheld = sum(1 for c in citations if c.redacted) + sum(
            1 for before, after in zip(steps, redacted_steps, strict=True) if before is not after
        )
        await audit_withholding(
            self._audit,
            actor_id=self._owner_id,
            surface="run",
            resource_type="run",
            resource_id=str(run.id),
            requested_documents=len(requested),
            permitted_documents=len(permitted),
            redacted=withheld,
            request_id=self._request_id,
            source_ip=self._source_ip,
        )
        return RunDetail(run=run, steps=redacted_steps, citations=citations)

    @staticmethod
    def _cited_document_ids(citations: list[CitationView], steps: list[RunStep]) -> set[UUID]:
        """Every document this response would disclose, across both copies."""
        ids = {c.document_id for c in citations}
        for step in steps:
            document_id = _step_document_id(step)
            if document_id is not None:
                ids.add(document_id)
        return ids

    async def _permitted_documents(
        self, citations: list[CitationView], steps: list[RunStep]
    ) -> set[UUID]:
        """Which cited documents the CALLER may still retrieve (#536, #554 review).

        One query over the union of the two surfaces' document ids, through the same
        INV-2 chokepoint retrieval uses — so connector-ACL mode and ADR-0022 group
        principals are inherited rather than re-implemented.
        """
        ids = self._cited_document_ids(citations, steps)
        if not ids:
            return set()
        if self._allow_set is None:
            group_ids, external_group_ids = await self._groups.user_group_principals(self._owner_id)
            self._allow_set = AllowSet.for_user(
                tenant_id=self._tenant_id,
                user_id=self._owner_id,
                group_ids=group_ids,
                external_group_ids=external_group_ids,
            )
        return await resolve_permitted_documents(
            self._session, allow_set=self._allow_set, document_ids=ids
        )


# --- Control service (POST /runs/{id}/resume|cancel|reroute) ----------------


@dataclass(frozen=True, slots=True)
class RunControlResult:
    """The outcome of a human handoff action on an escalated run (#239).

    ``run`` is the run after the action; ``requeued`` is True when the action put the
    run back on the queue (resume / reroute) so the caller enqueues the run task
    **after-commit** (mirroring run-now); cancel does not re-enqueue.
    """

    run: Run
    requeued: bool


#: Statuses the owner may cancel (#376): still waiting, in flight, or awaiting a human.
_CANCELLABLE_STATUSES: tuple[RunStatus, ...] = (
    RunStatus.QUEUED,
    RunStatus.RUNNING,
    RunStatus.ESCALATED,
)


def _not_cancellable() -> ConflictError:
    """409 for cancelling a run that already finished (illegal transition, INV-8)."""
    return ConflictError(
        "Only a queued, running or escalated run can be cancelled.",
        code="run_not_cancellable",
    )


class RunsControlService:
    """Resume / cancel / reroute a run — the human handoff (E7-5, #239; cancel #376).

    Constructed per-request with the session + the resolved ``tenant_id`` / ``owner_id``
    (from the token, never request input) + the audit sink. Owner-scoped like the read
    service: a run in another tenant or owned by another user is **404** (existence
    non-disclosure, INV-1/INV-2), never 403. An escalated run is **never silently
    dropped** — every handoff writes a new status and audits the human's decision
    (INV-6). Resume/reroute apply only to a run awaiting a human (else **409**,
    illegal transition, INV-8); cancel also closes a ``queued``/``running`` run, so a
    stuck run is never left reading as healthy (#376). Cancelling a finished run is
    a **409**.

    The caller owns the transaction boundary (the service flushes, the router commits);
    for resume/reroute the router enqueues the run task after-commit (the run-now
    pattern) so a broker outage never rolls back the requeue.
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        owner_id: UUID,
        audit: AuditSink,
        denials: PermissionDeniedContext,
    ) -> None:
        self._session = session
        self._runs = RunRepository(session, tenant_id)
        self._users = UserRepository(session, tenant_id)
        self._tenant_id = tenant_id
        self._owner_id = owner_id
        self._audit = audit
        denials.assert_user(tenant_id, owner_id)
        self._denials = denials
        self._request_id = denials.request_id
        self._source_ip = denials.source_ip

    @audited_resource("run.resume", "run", "run_id")
    async def resume(self, run_id: UUID) -> RunControlResult:
        """Resume an escalated run — re-enqueue it from the escalation point (E7-5).

        Resets the run to ``queued`` (clearing the escalation error) so the run task
        re-drives it, and audits ``run.resumed``. Not escalated → 409; not visible →
        404. The router enqueues the task after-commit.
        """
        run = await self._load_escalated(run_id, attempted_action="run.resume")
        requeued = await self._runs.mark_queued(run.id)
        if requeued is None:
            raise NotFoundError("Run not found.")
        await self._emit(AuditAction.RUN_RESUMED, run, metadata={"from_status": run.status.value})
        return RunControlResult(run=requeued, requeued=True)

    @audited_resource("run.cancel", "run", "run_id")
    async def cancel(self, run_id: UUID) -> RunControlResult:
        """Cancel a queued, running or escalated run — close it (E7-5, #376).

        Writes a permanent terminal (``failed`` with a ``cancelled`` reason — the run
        status set has no distinct ``cancelled`` member, so the human's decision is
        carried in the typed ``error`` + the ``run.cancelled`` audit event) and does
        **not** re-enqueue. A ``queued``/``running`` run (e.g. one stuck behind a
        stopped worker) is closed by the same atomic compare-and-set the stale-run
        reaper uses, which fences the worker: a later claim or terminal write loses,
        so no late transcript, audit or delivery lands. It does not interrupt a tool
        call already executing (ADR-0015 §5). A finished run → 409 (INV-8, incl.
        one that finished concurrently); not visible / vanished → 404. Cancel is always an
        explicit, audited human decision.
        """
        run = await self._load_owned(run_id, attempted_action="run.cancel")
        if run.status not in _CANCELLABLE_STATUSES:
            raise _not_cancellable()
        escalated = run.status is RunStatus.ESCALATED
        cancelled = await self._runs.cancel_active(
            run.id,
            statuses=_CANCELLABLE_STATUSES,
            finished_at=datetime.now(UTC),
            error=RunError(
                code="cancelled",
                message=(
                    "The escalated run was cancelled by its owner."
                    if escalated
                    else "The run was cancelled by its owner."
                ),
            ),
        )
        if cancelled is None:
            # Lost the CAS. A row that is gone is a late-empty mutation (404, the
            # audited-resource denial); one that reached a terminal between the read
            # and the CAS (the worker / reaper / another Cancel won) is a 409.
            if await self._runs.get(run.id) is None:
                raise NotFoundError("Run not found.")
            raise _not_cancellable()
        await self._emit(AuditAction.RUN_CANCELLED, run, metadata={"from_status": run.status.value})
        return RunControlResult(run=cancelled, requeued=False)

    @audited_resource("run.reroute", "run", "run_id")
    async def reroute(self, run_id: UUID, *, to_owner_id: UUID) -> RunControlResult:
        """Reroute an escalated run to another owner, then re-enqueue it (E7-5).

        Reassigns the run's ``owner_id`` (its execution principal) to ``to_owner_id``
        and resets it to ``queued`` so it re-drives **as the new owner** — the reroute
        never widens access (the new owner's grants apply, INV-2). ``to_owner_id`` must
        be a user in the caller's tenant (else 404, existence non-disclosure) and not
        the current owner (else 422 — a no-op reroute is malformed). Not escalated →
        409; not visible → 404. Audits ``run.rerouted`` with both owners.
        """
        run = await self._load_escalated(run_id, attempted_action="run.reroute")
        if to_owner_id == run.owner_id:
            raise ValidationError(
                "Cannot reroute a run to its current owner.", code="reroute_same_owner"
            )
        target = await self._users.get(to_owner_id)
        if target is None:
            # A cross-tenant / unknown target is non-existent to this tenant (INV-1).
            await self._denials.emit(
                resource_type="user",
                resource_id=str(to_owner_id),
                attempted_action="run.reroute",
                reason="target_not_in_tenant",
            )
            raise NotFoundError("Reroute target not found.")
        await self._runs.reassign_owner(run.id, owner_id=to_owner_id)
        requeued = await self._runs.mark_queued(run.id)
        if requeued is None:
            raise NotFoundError("Run not found.")
        await self._emit(
            AuditAction.RUN_REROUTED,
            run,
            metadata={"from_owner_id": str(run.owner_id), "to_owner_id": str(to_owner_id)},
        )
        return RunControlResult(run=requeued, requeued=True)

    async def _load_escalated(self, run_id: UUID, *, attempted_action: str) -> Run:
        """Load an owned, escalated run or raise (404 not visible / 409 not escalated)."""
        run = await self._load_owned(run_id, attempted_action=attempted_action)
        if run.status is not RunStatus.ESCALATED:
            # Only a run awaiting a human can be resumed/rerouted (INV-8).
            raise ConflictError(
                "Only an escalated run can be resumed or rerouted.",
                code="run_not_escalated",
            )
        return run

    async def _load_owned(self, run_id: UUID, *, attempted_action: str) -> Run:
        """Load a run the caller owns or raise 404 (existence non-disclosure)."""
        run = await self._runs.get(run_id)
        if run is None or run.owner_id != self._owner_id:
            # Cross-tenant / non-owned → 404 (existence non-disclosure, INV-1/INV-2).
            await self._denials.emit(
                resource_type="run",
                resource_id=str(run_id),
                attempted_action=attempted_action,
                reason="not_visible",
            )
            raise NotFoundError("Run not found.")
        return run

    async def _emit(self, action: AuditAction, run: Run, *, metadata: dict[str, object]) -> None:
        """Audit a human handoff on the escalated run (INV-6), actor = the caller."""
        await self._audit.emit(
            action=action,
            actor=AuditActor.user(self._owner_id),
            resource_type="run",
            resource_id=str(run.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata=metadata,
        )


__all__ = [
    "RunControlResult",
    "RunDetail",
    "RunPage",
    "RunsControlService",
    "RunsReadService",
    "TransientRunRetry",
    "enqueue_manual_run",
    "execute_run",
]
