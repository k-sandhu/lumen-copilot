"""Connector sync-poll beat task — periodic incremental syncs (ADR-0019 §3, #453).

The polling half of the change-detection cadence: on-demand syncs exist
(``POST /sources/{id}/sync``), and this **periodic beat task** keeps every
connected managed source fresh without user action — the static
``beat_schedule`` entry (registered in :func:`app.tasks.scheduler.configure_beat`)
fires ``lumen.poll_connector_syncs`` every ``CONNECTOR_SYNC_INTERVAL_MINUTES``.

Cross-tenant discovery runs under a **bypass**-scoped session (the one source
read that spans tenants, mirroring the run-digest sweep); each source is then
enqueued through the existing single enqueue seam
(:func:`app.tasks.sync_source.enqueue_source_sync`) so the **per-tenant fetch
rate limit** (ADR-0009 §3) applies unchanged — the poll can never make the
worker fan out unbounded fetches. Webhooks/push notification stay out (E7-2,
the epic scope fence).

The same beat carries the **stranded-ingestion sweep**. Both incremental sync
and direct-upload completion commit durable rows before their after-commit task
publication. A crash or broker fault in that window leaves a ``pending`` row
with no live task; the reindex backfill cannot repair it because it can re-index
chunks, not create them. The sweep re-drives the **idempotent** ingestion task
for uploaded or connector documents left ``pending``/``processing`` past
``CONNECTOR_INGEST_RECOVERY_MINUTES``. Media kinds are routed to their bounded
queue, so recovery cannot bypass the FFmpeg/provider concurrency control.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import structlog

from app.core.config import Settings, get_settings
from app.db.repositories import SourceReconcileRepository
from app.db.session import session_scope, tenant_session_scope
from app.db.tenant_context import bind_bypass
from app.domain.entities import DocumentKind
from app.services.sources_service import reap_stale_sync
from app.tasks.celery_app import celery_app
from app.tasks.ingest import enqueue_ingestion
from app.tasks.runner import run_task
from app.tasks.sync_source import enqueue_source_sync

log = structlog.get_logger(__name__)

# Bounded batch per stale-sync reap sweep (mirrors ``run_reaper._REAP_BATCH_LIMIT``);
# the beat re-runs to drain any backlog.
_STALE_SYNC_REAP_BATCH = 100


async def reap_stale_syncs_async(
    settings: Settings,
    *,
    now: datetime | None = None,
) -> int:
    """Recover sources left in ``syncing`` past their sync lease (#898).

    Cross-tenant discovery under a **bypass**-scoped session finds all sources
    (managed and web) still ``syncing`` whose worker lease has lapsed — or that
    have sat unclaimed past ``CONNECTOR_SYNC_LEASE_SECONDS``. Each candidate is
    then transitioned to ``error`` (with a sanitized ``last_error``, cleared
    lease, and INV-6 ``source.synced`` audit event) in its own tenant-bound
    transaction via :func:`app.services.sources_service.reap_stale_sync`.

    Active/fresh ``syncing`` sources are left untouched. One candidate failure
    never stops the sweep — its transaction rolls back and it remains eligible
    for the next beat.
    """
    moment = now or datetime.now(UTC)
    cutoff = moment - timedelta(seconds=settings.connector_sync_lease_seconds)
    async with session_scope() as session:
        await bind_bypass(session)
        candidates = await SourceReconcileRepository(session).list_stale_syncing(
            now=moment, stale_before=cutoff, limit=_STALE_SYNC_REAP_BATCH
        )

    reaped = 0
    for tenant_id, source_id in candidates:
        try:
            async with tenant_session_scope(tenant_id) as session:
                did_reap = await reap_stale_sync(
                    session,
                    tenant_id=tenant_id,
                    source_id=source_id,
                    now=moment,
                    stale_before=cutoff,
                )
            if did_reap:
                reaped += 1
        except Exception as exc:  # noqa: BLE001 — one candidate must not stop the sweep
            log.warning(
                "connector_poll.stale_sync_reap_failed",
                source_id=str(source_id),
                tenant_id=str(tenant_id),
                error_type=type(exc).__name__,
            )
    if reaped:
        log.warning(
            "connector_poll.stale_syncs_reaped",
            scanned=len(candidates),
            reaped=reaped,
        )
    return reaped


async def _poll_all(
    settings: Settings,
    *,
    now: datetime | None = None,
    reap_stale: bool = True,
) -> int:
    """Enqueue a sync for every pollable connected managed source.

    First recovers any source left in ``syncing`` past its lease (#898) so
    crashed workers never strand sources permanently; then discovers every
    credentialed (``auth_secret_ref``) source that is resting
    (``ready``/``error``) or stale ``syncing`` (skipping active in-flight
    syncs). Returns the number of syncs enqueued. Idempotent: a missed poll
    simply means the next interval catches up (a stalled sync also
    progressively hides ACL-mirrored content via the freshness window — fail
    closed).
    """
    moment = now or datetime.now(UTC)
    if reap_stale:
        await reap_stale_syncs_async(settings, now=moment)
    cutoff = moment - timedelta(seconds=settings.connector_sync_lease_seconds)
    async with session_scope() as session:
        await bind_bypass(session)
        pairs = await SourceReconcileRepository(session).list_connected_pollable(
            now=moment, stale_before=cutoff
        )

    for tenant_id, source_id in pairs:
        # The single enqueue seam: per-tenant rate limit + bounded broker I/O.
        enqueue_source_sync(tenant_id, source_id)
    if pairs:
        log.info("connector_poll.enqueued", count=len(pairs))
    return len(pairs)


async def _sweep_stranded(settings: Settings) -> int:
    """Re-drive ingestion for any document stranded pre-ingestion.

    The recovery for the post-commit publish window: the document is durable,
    then ingestion is enqueued. A crash/broker fault in between leaves a
    ``pending`` document with no chunks — retrievable by nobody.

    Finds those rows cross-tenant (bypass-scoped, bounded, and only past the
    ``CONNECTOR_INGEST_RECOVERY_MINUTES`` age threshold so a genuinely in-flight
    ingestion is left alone) and enqueues the **idempotent** ingestion task for
    each through its single enqueue seam. Re-driving a document that turned out
    to be healthy is harmless: the pipeline replaces its chunks.
    """
    cutoff = datetime.now(UTC) - timedelta(minutes=settings.connector_ingest_recovery_minutes)
    async with session_scope() as session:
        await bind_bypass(session)
        stranded = await SourceReconcileRepository(session).reserve_stranded_ingestion_documents(
            older_than=cutoff, limit=settings.connector_ingest_recovery_batch
        )

    for tenant_id, document_id, _status, kind in stranded:
        if kind in {DocumentKind.AUDIO, DocumentKind.VIDEO}:
            enqueue_ingestion(tenant_id, document_id, media=True)
        else:
            enqueue_ingestion(tenant_id, document_id)
    if stranded:
        pending = sum(1 for _tid, _did, state, _kind in stranded if state.value == "pending")
        processing = len(stranded) - pending
        log.warning(
            "ingestion.stranded_documents_redriven",
            count=len(stranded),
            pending_count=pending,
            processing_count=processing,
            older_than_minutes=settings.connector_ingest_recovery_minutes,
        )
    return len(stranded)


@celery_app.task(  # type: ignore[misc]  # celery's task decorator is untyped
    name="lumen.poll_connector_syncs",
    acks_late=True,
)
def poll_connector_syncs() -> dict[str, object]:
    """Celery entrypoint the connector-sync beat fires (the sync wrapper).

    Drives stale-sync recovery (:func:`reap_stale_syncs_async`),
    :func:`_poll_all`, and the stranded-ingestion recovery sweep
    (:func:`_sweep_stranded`) on a fresh event loop via ``run_task`` (engine
    disposed per run, #140). Returns a JSON-able summary.
    """
    settings = get_settings()

    async def _run() -> tuple[int, int, int]:
        moment = datetime.now(UTC)
        reaped = await reap_stale_syncs_async(settings, now=moment)
        enqueued = await _poll_all(settings, now=moment, reap_stale=False)
        recovered = await _sweep_stranded(settings)
        return reaped, enqueued, recovered

    reaped, enqueued, recovered = run_task(_run())
    return {"reaped": reaped, "enqueued": enqueued, "recovered": recovered}
