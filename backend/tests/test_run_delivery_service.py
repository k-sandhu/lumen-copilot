"""Run-delivery service tests — the in-app inbox + digest (issue #238, ADR-0015 §6).

Drives :mod:`app.services.run_delivery_service` **offline** over a SQLite DB (no
Postgres / Redis / model): a completed run produces an in-app delivery for its owner
(AC-1), a digest-configured schedule batches its runs into a periodic in-app digest
(AC-2), a delivery can be marked read, and a produce failure is written as a
``failed`` row — never a silent drop (AC-3). The mandatory negatives: a cross-tenant
delivery id → 404 (INV-1), another owner's delivery → 404 (INV-2).

Deliveries are produced by :func:`deliver_run` (the hook the run task calls on
completion) and read/mutated through :class:`RunDeliveryService`; runs are seeded
directly through the repository (executing the full agentic loop is
``test_runs_service``'s concern). A no-op audit sink captures the INV-6 events.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.errors import NotFoundError
from app.db import models
from app.db.repositories import (
    AssistantRepository,
    AssistantVersionRepository,
    AuditEventRepository,
    RunDeliveryRepository,
    RunRepository,
    ScheduleRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.audit import AuditAction
from app.domain.entities import (
    AssistantStatus,
    AutonomyLevel,
    DigestCadence,
    KnowledgeScope,
    Role,
    RunDeliveryKind,
    RunDeliveryStatus,
    RunStatus,
    RunTrigger,
    ScheduleDelivery,
)
from app.domain.scheduling import cadence_from_cron
from app.services.assistants_service import config_from_assistant
from app.services.audit import AuditSink
from app.services.run_delivery_service import (
    RunDeliveryService,
    build_digest_for_tenant,
    deliver_run,
)
from app.services.schedules_service import SchedulesService
from tests._audit_helpers import RecordingDurableAuditTransactions, denial_context
from tests._db_helpers import copy_sqlite_schema

import app.db.models  # noqa: F401  isort: skip


class _Ctx:
    def __init__(
        self,
        *,
        sessionmaker: async_sessionmaker[AsyncSession],
        tenant_a: uuid.UUID,
        tenant_b: uuid.UUID,
        alice_id: uuid.UUID,
        bob_id: uuid.UUID,
        carol_id: uuid.UUID,
        assistant_a: uuid.UUID,
        version_a: uuid.UUID,
        assistant_b: uuid.UUID,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b
        self.alice_id = alice_id
        self.bob_id = bob_id
        self.carol_id = carol_id
        self.assistant_a = assistant_a
        self.version_a = version_a
        self.assistant_b = assistant_b


@pytest_asyncio.fixture
async def ctx() -> AsyncIterator[_Ctx]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        async with factory() as seed:
            ta = await TenantRepository(seed).create(name="Acme")
            tb = await TenantRepository(seed).create(name="Globex")
            alice = await UserRepository(seed, ta.id).create(
                email="alice@acme.test", password_hash="x", roles=[Role.MEMBER]
            )
            bob = await UserRepository(seed, ta.id).create(
                email="bob@acme.test", password_hash="x", roles=[Role.MEMBER]
            )
            carol = await UserRepository(seed, tb.id).create(
                email="carol@globex.test", password_hash="x", roles=[Role.MEMBER]
            )
            assistants = AssistantRepository(seed, ta.id)
            assistant = await assistants.create(
                owner_id=alice.id,
                name="Weekly summary",
                knowledge_scope=KnowledgeScope.empty(),
                tool_allowlist=(),
                autonomy_level=AutonomyLevel.SUGGEST,
                backup_owner_id=bob.id,
            )
            await assistants.update(assistant.id, fields={"status": AssistantStatus.PUBLISHED})
            published = await assistants.get(assistant.id)
            version = await AssistantVersionRepository(seed, ta.id).add(
                assistant_id=assistant.id,
                version=1,
                author_id=alice.id,
                config=config_from_assistant(published),
            )
            b_assistants = AssistantRepository(seed, tb.id)
            b_assistant = await b_assistants.create(
                owner_id=carol.id,
                name="Globex",
                knowledge_scope=KnowledgeScope.empty(),
                tool_allowlist=(),
                autonomy_level=AutonomyLevel.SUGGEST,
                backup_owner_id=None,
            )
            await seed.commit()
            yield _Ctx(
                sessionmaker=factory,
                tenant_a=ta.id,
                tenant_b=tb.id,
                alice_id=alice.id,
                bob_id=bob.id,
                carol_id=carol.id,
                assistant_a=assistant.id,
                version_a=version.id,
                assistant_b=b_assistant.id,
            )
    finally:
        await engine.dispose()


def _audit(session: AsyncSession, tenant_id: uuid.UUID) -> AuditSink:
    return AuditSink(AuditEventRepository(session, tenant_id))


async def _completed_run(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    owner_id: uuid.UUID,
    assistant_id: uuid.UUID,
    version_id: uuid.UUID | None,
    schedule_id: uuid.UUID | None = None,
    status: RunStatus = RunStatus.SUCCEEDED,
    summary: str | None = "The weekly summary is ready.",
    trigger: RunTrigger = RunTrigger.SCHEDULE,
):
    runs = RunRepository(session, tenant_id)
    run = await runs.create(
        owner_id=owner_id,
        assistant_id=assistant_id,
        assistant_version_id=version_id,
        trigger=trigger,
        schedule_id=schedule_id,
    )
    terminal = await runs.mark_terminal(
        run.id, status=status, finished_at=datetime.now(UTC), summary=summary
    )
    assert terminal is not None
    return terminal


# --- AC-1: a completed run creates a delivery for its owner ------------------


async def test_completed_run_creates_inbox_delivery_for_owner(ctx: _Ctx) -> None:
    """AC-1: a completed run lands in the owner's inbox with its summary + a run link."""
    async with ctx.sessionmaker() as session:
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
        )
        delivery = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()

    assert delivery is not None
    assert delivery.recipient_id == ctx.alice_id
    assert delivery.run_id == run.id
    assert delivery.kind is RunDeliveryKind.INBOX
    assert delivery.status is RunDeliveryStatus.DELIVERED
    assert delivery.summary == "The weekly summary is ready."

    # And it appears in the owner's inbox via the read service.
    async with ctx.sessionmaker() as session:
        service = RunDeliveryService(
            session,
            tenant_id=ctx.tenant_a,
            recipient_id=ctx.alice_id,
            audit=_audit(session, ctx.tenant_a),
            denials=denial_context(
                RecordingDurableAuditTransactions(),
                session,
                ctx.tenant_a,
                ctx.alice_id,
            ),
            request_id="req",
            source_ip="ip",
        )
        page = await service.list_(cursor=None, limit=20)
        assert {d.id for d in page.items} == {delivery.id}


async def test_deliver_run_is_idempotent(ctx: _Ctx) -> None:
    """A redelivered run task never double-notifies (INV-8, at-least-once safe)."""
    async with ctx.sessionmaker() as session:
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
        )
        first = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        second = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()

    assert first is not None
    # The second call produced no new inbox delivery.
    assert second is None
    async with ctx.sessionmaker() as session:
        rows = await RunDeliveryRepository(session, ctx.tenant_a).list_for_recipient_page(
            ctx.alice_id, limit=20
        )
        assert len(rows) == 1


async def test_failed_run_still_delivered_never_silent(ctx: _Ctx) -> None:
    """AC-3: a failed run still reaches the inbox (visible + retryable), never silent."""
    async with ctx.sessionmaker() as session:
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
            status=RunStatus.FAILED,
            summary=None,
        )
        delivery = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()

    assert delivery is not None
    assert delivery.run_id == run.id
    # The delivery is a queryable row the owner sees; the run detail carries the error.
    assert delivery.status is RunDeliveryStatus.DELIVERED


# --- AC-2: low-frequency runs batch into a digest ---------------------------


async def _schedule_with_digest(ctx: _Ctx, session: AsyncSession) -> uuid.UUID:
    schedule = await ScheduleRepository(session, ctx.tenant_a).create(
        owner_id=ctx.alice_id,
        assistant_id=ctx.assistant_a,
        cadence=cadence_from_cron("0 9 * * 1"),
        timezone="UTC",
        delivery=ScheduleDelivery(inbox=False, digest=DigestCadence.DAILY),
    )
    return schedule.id


async def test_digest_schedule_batches_runs(ctx: _Ctx) -> None:
    """AC-2: a digest-configured schedule's runs are pending until the digest fires."""
    async with ctx.sessionmaker() as session:
        schedule_id = await _schedule_with_digest(ctx, session)
        for _ in range(3):
            run = await _completed_run(
                session,
                ctx.tenant_a,
                owner_id=ctx.alice_id,
                assistant_id=ctx.assistant_a,
                version_id=ctx.version_a,
                schedule_id=schedule_id,
            )
            await deliver_run(
                session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
            )
        await session.commit()

    # Three PENDING digest deliveries, no immediate inbox delivery (inbox=false).
    async with ctx.sessionmaker() as session:
        deliveries = RunDeliveryRepository(session, ctx.tenant_a)
        pending = await deliveries.list_pending_digest(limit=100)
        assert len(pending) == 3
        assert all(d.kind is RunDeliveryKind.DIGEST for d in pending)
        assert all(d.status is RunDeliveryStatus.PENDING for d in pending)

    # The digest beat rolls them into DELIVERED (surfaced in the inbox as one batch).
    async with ctx.sessionmaker() as session:
        batched = await build_digest_for_tenant(
            session, tenant_id=ctx.tenant_a, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()
        assert batched == 3

    async with ctx.sessionmaker() as session:
        deliveries = RunDeliveryRepository(session, ctx.tenant_a)
        assert await deliveries.list_pending_digest(limit=100) == []
        page = await deliveries.list_for_recipient_page(ctx.alice_id, limit=100)
        assert len(page) == 3
        assert all(d.status is RunDeliveryStatus.DELIVERED for d in page)


async def test_digest_batch_is_idempotent(ctx: _Ctx) -> None:
    """A second digest sweep over an already-delivered batch does nothing."""
    async with ctx.sessionmaker() as session:
        schedule_id = await _schedule_with_digest(ctx, session)
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
            schedule_id=schedule_id,
        )
        await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()
    async with ctx.sessionmaker() as session:
        assert await build_digest_for_tenant(session, tenant_id=ctx.tenant_a) == 1
        await session.commit()
    async with ctx.sessionmaker() as session:
        assert await build_digest_for_tenant(session, tenant_id=ctx.tenant_a) == 0


# --- mark-read --------------------------------------------------------------


async def test_mark_read_stamps_and_is_idempotent(ctx: _Ctx) -> None:
    async with ctx.sessionmaker() as session:
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
        )
        delivery = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()
    assert delivery is not None

    async with ctx.sessionmaker() as session:
        service = RunDeliveryService(
            session,
            tenant_id=ctx.tenant_a,
            recipient_id=ctx.alice_id,
            audit=_audit(session, ctx.tenant_a),
            denials=denial_context(
                RecordingDurableAuditTransactions(), session, ctx.tenant_a, ctx.alice_id
            ),
            request_id="req",
            source_ip="ip",
        )
        read = await service.mark_read(delivery.id)
        await session.commit()
        assert read.status is RunDeliveryStatus.READ
        assert read.read_at is not None
        first_read_at = read.read_at

    # Re-marking is idempotent — read_at unchanged.
    async with ctx.sessionmaker() as session:
        service = RunDeliveryService(
            session,
            tenant_id=ctx.tenant_a,
            recipient_id=ctx.alice_id,
            audit=_audit(session, ctx.tenant_a),
            denials=denial_context(
                RecordingDurableAuditTransactions(), session, ctx.tenant_a, ctx.alice_id
            ),
            request_id="req",
            source_ip="ip",
        )
        again = await service.mark_read(delivery.id)
        assert again.status is RunDeliveryStatus.READ
        # Idempotent: the first open's timestamp stands (compare tz-naive — SQLite
        # drops tzinfo on reload; the wall-clock value is unchanged).
        assert again.read_at is not None
        assert again.read_at.replace(tzinfo=None) == first_read_at.replace(tzinfo=None)


# --- Negatives: INV-1 / INV-2 -----------------------------------------------


async def test_cross_tenant_delivery_mark_read_is_404(ctx: _Ctx) -> None:
    """INV-1: a delivery in another tenant is 404 (existence non-disclosure)."""
    # Carol (tenant B) has a completed run + delivery.
    async with ctx.sessionmaker() as session:
        carol_run = await _completed_run(
            session,
            ctx.tenant_b,
            owner_id=ctx.carol_id,
            assistant_id=ctx.assistant_b,
            version_id=None,
            trigger=RunTrigger.MANUAL,
        )
        carol_delivery = await deliver_run(
            session, tenant_id=ctx.tenant_b, run=carol_run, audit=_audit(session, ctx.tenant_b)
        )
        await session.commit()
    assert carol_delivery is not None

    # Alice (tenant A) cannot mark carol's delivery read — 404.
    async with ctx.sessionmaker() as session:
        service = RunDeliveryService(
            session,
            tenant_id=ctx.tenant_a,
            recipient_id=ctx.alice_id,
            audit=_audit(session, ctx.tenant_a),
            denials=denial_context(
                RecordingDurableAuditTransactions(), session, ctx.tenant_a, ctx.alice_id
            ),
            request_id="req",
            source_ip="ip",
        )
        with pytest.raises(NotFoundError):
            await service.mark_read(carol_delivery.id)


async def test_other_owner_delivery_mark_read_is_404(ctx: _Ctx) -> None:
    """INV-2: a delivery addressed to another user in the same tenant is 404, not 403."""
    async with ctx.sessionmaker() as session:
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
        )
        delivery = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()
    assert delivery is not None

    # Bob (same tenant, different user) cannot see alice's delivery — 404.
    async with ctx.sessionmaker() as session:
        service = RunDeliveryService(
            session,
            tenant_id=ctx.tenant_a,
            recipient_id=ctx.bob_id,
            audit=_audit(session, ctx.tenant_a),
            denials=denial_context(
                RecordingDurableAuditTransactions(), session, ctx.tenant_a, ctx.bob_id
            ),
            request_id="req",
            source_ip="ip",
        )
        with pytest.raises(NotFoundError):
            await service.mark_read(delivery.id)
        # And bob's inbox list is empty (the delivery is alice's).
        page = await service.list_(cursor=None, limit=20)
        assert page.items == []


async def test_manual_run_delivers_to_inbox_by_default(ctx: _Ctx) -> None:
    """A manual run (no schedule) always lands in the inbox (the v1 default)."""
    async with ctx.sessionmaker() as session:
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
            schedule_id=None,
            trigger=RunTrigger.MANUAL,
        )
        delivery = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()
    assert delivery is not None
    assert delivery.kind is RunDeliveryKind.INBOX
    assert delivery.schedule_id is None


# --- Issue #583 regressions: no-digest duplicate deliveries & idempotency ----


def test_delivery_plan_normalizes_digest_modes() -> None:
    """Pure domain check (zero mocks): NONE and None never plan a digest delivery."""
    no_digest_explicit = ScheduleDelivery(inbox=True, digest=DigestCadence.NONE).to_plan()
    assert no_digest_explicit.inbox is True
    assert no_digest_explicit.has_digest is False
    assert no_digest_explicit.digest is None
    assert no_digest_explicit.kinds == (RunDeliveryKind.INBOX,)

    no_digest_null = ScheduleDelivery(inbox=True, digest=None).to_plan()
    assert no_digest_null.has_digest is False
    assert no_digest_null.kinds == (RunDeliveryKind.INBOX,)

    digest_only = ScheduleDelivery(inbox=False, digest=DigestCadence.DAILY).to_plan()
    assert digest_only.inbox is False
    assert digest_only.has_digest is True
    assert digest_only.digest is DigestCadence.DAILY
    assert digest_only.kinds == (RunDeliveryKind.DIGEST,)

    both = ScheduleDelivery(inbox=True, digest=DigestCadence.WEEKLY).to_plan()
    assert both.inbox is True
    assert both.has_digest is True
    assert both.kinds == (RunDeliveryKind.INBOX, RunDeliveryKind.DIGEST)

    neither = ScheduleDelivery(inbox=False, digest=DigestCadence.NONE).to_plan()
    assert neither.inbox is False
    assert neither.has_digest is False
    assert neither.kinds == ()


async def test_no_digest_schedule_creates_only_single_immediate_inbox_delivery(ctx: _Ctx) -> None:
    """Regression #583: DigestCadence.NONE ('No digest') must NEVER queue a digest row.

    The schedule editor sends ``{"inbox": true, "digest": "none"}``. Previously
    ``deliver_run`` checked ``config.digest is not None``, which is True for
    ``DigestCadence.NONE``, creating both an immediate ``delivered`` inbox row
    and a duplicate ``pending`` digest row for the same run.
    """
    async with ctx.sessionmaker() as session:
        schedule = await ScheduleRepository(session, ctx.tenant_a).create(
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            cadence=cadence_from_cron("0 9 * * 1"),
            timezone="UTC",
            delivery=ScheduleDelivery(inbox=True, digest=DigestCadence.NONE),
        )
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
            schedule_id=schedule.id,
        )
        delivery = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()

    assert delivery is not None
    assert delivery.kind is RunDeliveryKind.INBOX
    assert delivery.status is RunDeliveryStatus.DELIVERED

    async with ctx.sessionmaker() as session:
        deliveries = RunDeliveryRepository(session, ctx.tenant_a)
        all_rows = await deliveries.list_for_recipient_page(ctx.alice_id, limit=100)
        assert len(all_rows) == 1
        assert all_rows[0].id == delivery.id
        assert all_rows[0].kind is RunDeliveryKind.INBOX
        assert all_rows[0].status is RunDeliveryStatus.DELIVERED
        # Zero digest-queued entries.
        assert await deliveries.list_pending_digest(limit=100) == []
        # Exactly one run.delivered audit event.
        events = await AuditEventRepository(session, ctx.tenant_a).list_recent(limit=50)
        delivered_events = [e for e in events if e.action == AuditAction.RUN_DELIVERED.value]
        assert len(delivered_events) == 1


async def test_no_digest_retry_is_idempotent_with_single_audit_and_row(ctx: _Ctx) -> None:
    """Regression #583: repeated deliver_run retries cannot duplicate rows or audit events."""
    async with ctx.sessionmaker() as session:
        schedule = await ScheduleRepository(session, ctx.tenant_a).create(
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            cadence=cadence_from_cron("0 9 * * 1"),
            timezone="UTC",
            delivery=ScheduleDelivery(inbox=True, digest=DigestCadence.NONE),
        )
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
            schedule_id=schedule.id,
        )
        first = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        second = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        third = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()

    assert first is not None
    assert second is None
    assert third is None
    async with ctx.sessionmaker() as session:
        rows = await RunDeliveryRepository(session, ctx.tenant_a).list_for_recipient_page(
            ctx.alice_id, limit=100
        )
        assert [r.id for r in rows] == [first.id]
        events = await AuditEventRepository(session, ctx.tenant_a).list_recent(limit=50)
        delivered_events = [e for e in events if e.action == AuditAction.RUN_DELIVERED.value]
        assert len(delivered_events) == 1


async def test_digest_and_inbox_enabled_produces_exact_pair_and_no_extra_on_retry(
    ctx: _Ctx,
) -> None:
    """Digest + inbox creates exactly one INBOX (delivered) + one DIGEST (pending), idempotently."""
    async with ctx.sessionmaker() as session:
        schedule = await ScheduleRepository(session, ctx.tenant_a).create(
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            cadence=cadence_from_cron("0 9 * * 1"),
            timezone="UTC",
            delivery=ScheduleDelivery(inbox=True, digest=DigestCadence.DAILY),
        )
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
            schedule_id=schedule.id,
        )
        first = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        second = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()

    assert first is not None
    assert first.kind is RunDeliveryKind.INBOX
    assert second is None
    async with ctx.sessionmaker() as session:
        rows = await RunDeliveryRepository(session, ctx.tenant_a).list_for_recipient_page(
            ctx.alice_id, limit=100
        )
        assert len(rows) == 2
        by_kind = {r.kind: r for r in rows}
        assert set(by_kind) == {RunDeliveryKind.INBOX, RunDeliveryKind.DIGEST}
        assert by_kind[RunDeliveryKind.INBOX].status is RunDeliveryStatus.DELIVERED
        assert by_kind[RunDeliveryKind.DIGEST].status is RunDeliveryStatus.PENDING


async def test_schedule_mutation_and_deletion_after_dispatch_preserves_delivery_snapshot(
    ctx: _Ctx,
) -> None:
    """Regression #583: editing or deleting a schedule after run-now uses the dispatch snapshot."""
    async with ctx.sessionmaker() as session:
        svc = SchedulesService(
            session,
            tenant_id=ctx.tenant_a,
            owner_id=ctx.alice_id,
            roles=(Role.MEMBER,),
            audit=_audit(session, ctx.tenant_a),
            denials=denial_context(
                RecordingDurableAuditTransactions(), session, ctx.tenant_a, ctx.alice_id
            ),
        )
        # 1. Start with No digest -> enqueue via run_now -> mutate schedule to digest-only.
        sched_immediate = await svc.create(
            assistant_id=ctx.assistant_a,
            cadence=cadence_from_cron("0 9 * * 1"),
            timezone="UTC",
            delivery=ScheduleDelivery(inbox=True, digest=DigestCadence.NONE),
        )
        run_immediate = await svc.run_now(sched_immediate.id)
        await svc.update(
            sched_immediate.id,
            delivery=ScheduleDelivery(inbox=False, digest=DigestCadence.DAILY),
        )
        terminal_immediate = await RunRepository(session, ctx.tenant_a).mark_terminal(
            run_immediate.id,
            status=RunStatus.SUCCEEDED,
            finished_at=datetime.now(UTC),
            summary="Immediate snapshot wins.",
        )
        assert terminal_immediate is not None
        delivered_immediate = await deliver_run(
            session,
            tenant_id=ctx.tenant_a,
            run=terminal_immediate,
            audit=_audit(session, ctx.tenant_a),
        )

        # 2. Start with digest-only -> enqueue via run_now -> delete schedule before completion.
        sched_digest = await svc.create(
            assistant_id=ctx.assistant_a,
            cadence=cadence_from_cron("0 10 * * 1"),
            timezone="UTC",
            delivery=ScheduleDelivery(inbox=False, digest=DigestCadence.WEEKLY),
        )
        run_digest = await svc.run_now(sched_digest.id)
        await svc.delete(sched_digest.id)
        terminal_digest = await RunRepository(session, ctx.tenant_a).mark_terminal(
            run_digest.id,
            status=RunStatus.SUCCEEDED,
            finished_at=datetime.now(UTC),
            summary="Digest snapshot survives schedule deletion.",
        )
        assert terminal_digest is not None
        delivered_digest = await deliver_run(
            session,
            tenant_id=ctx.tenant_a,
            run=terminal_digest,
            audit=_audit(session, ctx.tenant_a),
        )
        await session.commit()

    assert delivered_immediate is not None
    assert delivered_immediate.kind is RunDeliveryKind.INBOX
    assert delivered_digest is None

    async with ctx.sessionmaker() as session:
        imm_rows = (
            (
                await session.execute(
                    select(models.RunDelivery).where(models.RunDelivery.run_id == run_immediate.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(imm_rows) == 1
        assert imm_rows[0].kind == RunDeliveryKind.INBOX.value
        assert imm_rows[0].status == RunDeliveryStatus.DELIVERED.value

        dig_rows = (
            (
                await session.execute(
                    select(models.RunDelivery).where(models.RunDelivery.run_id == run_digest.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(dig_rows) == 1
        assert dig_rows[0].kind == RunDeliveryKind.DIGEST.value
        assert dig_rows[0].status == RunDeliveryStatus.PENDING.value


async def test_db_uniqueness_constraint_prevents_duplicate_run_delivery_kind(ctx: _Ctx) -> None:
    """Regression #583: database uniqueness enforces one row per (tenant_id, run_id, kind)."""
    async with ctx.sessionmaker() as session:
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
        )
        repo = RunDeliveryRepository(session, ctx.tenant_a)
        await repo.create(
            recipient_id=ctx.alice_id,
            run_id=run.id,
            schedule_id=None,
            kind=RunDeliveryKind.INBOX,
            status=RunDeliveryStatus.DELIVERED,
            summary="First",
        )
        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                await repo.create(
                    recipient_id=ctx.alice_id,
                    run_id=run.id,
                    schedule_id=None,
                    kind=RunDeliveryKind.INBOX,
                    status=RunDeliveryStatus.DELIVERED,
                    summary="Duplicate",
                )


async def test_concurrent_duplicate_deliver_run_conflict_returns_idempotently(
    ctx: _Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression #583: a racing duplicate INSERT hitting IntegrityError resolves idempotently."""
    async with ctx.sessionmaker() as session:
        schedule = await ScheduleRepository(session, ctx.tenant_a).create(
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            cadence=cadence_from_cron("0 9 * * 1"),
            timezone="UTC",
            delivery=ScheduleDelivery(inbox=True, digest=DigestCadence.NONE),
        )
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
            schedule_id=schedule.id,
        )
        first = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()
    assert first is not None

    # Simulate a TOCTOU race where the pre-check missed the already-committed row
    # so the insert collides with uq_run_deliveries_tenant_run_kind.
    real_get_for_run = RunDeliveryRepository.get_for_run
    calls = 0

    async def _stale_first_read(
        self: RunDeliveryRepository, run_id: uuid.UUID, *, kind: RunDeliveryKind
    ):
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        return await real_get_for_run(self, run_id, kind=kind)

    monkeypatch.setattr(RunDeliveryRepository, "get_for_run", _stale_first_read)

    async with ctx.sessionmaker() as session:
        raced = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()

    # Must NOT fall into the failed-delivery fallback or emit a second row/audit.
    assert raced is None
    async with ctx.sessionmaker() as session:
        rows = await RunDeliveryRepository(session, ctx.tenant_a).list_for_recipient_page(
            ctx.alice_id, limit=100
        )
        assert [r.id for r in rows] == [first.id]
        assert rows[0].status is RunDeliveryStatus.DELIVERED
        events = await AuditEventRepository(session, ctx.tenant_a).list_recent(limit=50)
        delivered_events = [e for e in events if e.action == AuditAction.RUN_DELIVERED.value]
        assert len(delivered_events) == 1


async def test_non_terminal_run_produces_no_delivery(ctx: _Ctx) -> None:
    """Only legitimate terminal runs (#578) may produce deliveries."""
    async with ctx.sessionmaker() as session:
        queued = await RunRepository(session, ctx.tenant_a).create(
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            assistant_version_id=ctx.version_a,
            trigger=RunTrigger.SCHEDULE,
        )
        result = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=queued, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()

    assert result is None
    async with ctx.sessionmaker() as session:
        rows = await RunDeliveryRepository(session, ctx.tenant_a).list_for_recipient_page(
            ctx.alice_id, limit=100
        )
        assert rows == []


async def test_failed_no_digest_scheduled_run_creates_single_inbox_delivery(ctx: _Ctx) -> None:
    """A failed no-digest scheduled run still notifies the owner once without queuing a digest."""
    async with ctx.sessionmaker() as session:
        schedule = await ScheduleRepository(session, ctx.tenant_a).create(
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            cadence=cadence_from_cron("0 9 * * 1"),
            timezone="UTC",
            delivery=ScheduleDelivery(inbox=True, digest=DigestCadence.NONE),
        )
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
            schedule_id=schedule.id,
            status=RunStatus.FAILED,
            summary=None,
        )
        delivery = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()

    assert delivery is not None
    assert delivery.kind is RunDeliveryKind.INBOX
    assert delivery.status is RunDeliveryStatus.DELIVERED
    async with ctx.sessionmaker() as session:
        deliveries = RunDeliveryRepository(session, ctx.tenant_a)
        rows = await deliveries.list_for_recipient_page(ctx.alice_id, limit=100)
        assert len(rows) == 1
        assert await deliveries.list_pending_digest(limit=100) == []


async def test_cross_tenant_inbox_isolation_on_no_digest_schedule(ctx: _Ctx) -> None:
    """INV-1: Tenant B never sees or mutates Tenant A's no-digest scheduled delivery."""
    async with ctx.sessionmaker() as session:
        schedule = await ScheduleRepository(session, ctx.tenant_a).create(
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            cadence=cadence_from_cron("0 9 * * 1"),
            timezone="UTC",
            delivery=ScheduleDelivery(inbox=True, digest=DigestCadence.NONE),
        )
        run = await _completed_run(
            session,
            ctx.tenant_a,
            owner_id=ctx.alice_id,
            assistant_id=ctx.assistant_a,
            version_id=ctx.version_a,
            schedule_id=schedule.id,
        )
        delivery = await deliver_run(
            session, tenant_id=ctx.tenant_a, run=run, audit=_audit(session, ctx.tenant_a)
        )
        await session.commit()
    assert delivery is not None

    async with ctx.sessionmaker() as session:
        tenant_b_service = RunDeliveryService(
            session,
            tenant_id=ctx.tenant_b,
            recipient_id=ctx.carol_id,
            audit=_audit(session, ctx.tenant_b),
            denials=denial_context(
                RecordingDurableAuditTransactions(), session, ctx.tenant_b, ctx.carol_id
            ),
            request_id="req-b",
            source_ip="ip",
        )
        page = await tenant_b_service.list_(cursor=None, limit=20)
        assert page.items == []
        with pytest.raises(NotFoundError):
            await tenant_b_service.mark_read(delivery.id)
