"""Schedules API tests — the frozen ``/schedules`` contract (ADR-0015 §8, #236).

End-to-end against the real FastAPI app over an offline in-memory SQLite DB (no
Postgres / Redis / model), mirroring the runs/assistants API tests. Covers the frozen
CRUD + control routes and the mandatory negatives:

* create/list/get/patch/delete a schedule;
* ``pause`` / ``resume`` (idempotent) and ``run-now`` (202 → ``run_id``);
* no/bad token → **401** (INV-4);
* cross-tenant / non-owned schedule id → **404** (INV-1/INV-2);
* malformed cron / unknown timezone → **422** (INV-8);
* ``run-now`` on a paused schedule → **409** (INV-8);
* scheduling a disabled assistant → **422** (the mandatory negative).

The run-now Celery enqueue is stubbed so no broker is touched.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db_session
from app.auth import hash_password
from app.db.repositories import (
    AssistantRepository,
    AssistantVersionRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.entities import (
    AssistantStatus,
    AutonomyLevel,
    KnowledgeScope,
    Role,
)
from app.main import create_app
from app.services.assistants_service import config_from_assistant
from tests._audit_helpers import RecordingDurableAuditTransactions
from tests._db_helpers import copy_sqlite_schema

import app.db.models  # noqa: F401  isort: skip

_PASSWORD = "devpassword"
_NY = "America/New_York"


class _Seeded:
    def __init__(
        self,
        *,
        tenant_a: uuid.UUID,
        tenant_b: uuid.UUID,
        alice_id: uuid.UUID,
        bob_id: uuid.UUID,
        carol_id: uuid.UUID,
        assistant_id: uuid.UUID,
        disabled_assistant_id: uuid.UUID,
        carol_assistant_id: uuid.UUID,
    ) -> None:
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b
        self.alice_id = alice_id
        self.bob_id = bob_id
        self.carol_id = carol_id
        self.alice_email = "alice@acme.test"
        self.bob_email = "bob@acme.test"
        self.carol_email = "carol@globex.test"
        self.assistant_id = assistant_id
        self.disabled_assistant_id = disabled_assistant_id
        self.carol_assistant_id = carol_assistant_id


@pytest_asyncio.fixture
async def sessionmaker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        yield async_sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def seeded(sessionmaker: async_sessionmaker[AsyncSession]) -> _Seeded:
    async with sessionmaker() as seed:
        ta = await TenantRepository(seed).create(name="Acme")
        tb = await TenantRepository(seed).create(name="Globex")
        alice = await UserRepository(seed, ta.id).create(
            email="alice@acme.test", password_hash=hash_password(_PASSWORD), roles=[Role.MEMBER]
        )
        bob = await UserRepository(seed, ta.id).create(
            email="bob@acme.test", password_hash=hash_password(_PASSWORD), roles=[Role.MEMBER]
        )
        carol = await UserRepository(seed, tb.id).create(
            email="carol@globex.test", password_hash=hash_password(_PASSWORD), roles=[Role.MEMBER]
        )
        assistants = AssistantRepository(seed, ta.id)
        versions = AssistantVersionRepository(seed, ta.id)
        published = await assistants.create(
            owner_id=alice.id,
            name="Weekly",
            knowledge_scope=KnowledgeScope.empty(),
            tool_allowlist=(),
            autonomy_level=AutonomyLevel.SUGGEST,
            backup_owner_id=bob.id,
        )
        await assistants.update(published.id, fields={"status": AssistantStatus.PUBLISHED})
        head = await assistants.get(published.id)
        await versions.add(
            assistant_id=published.id,
            version=1,
            author_id=alice.id,
            config=config_from_assistant(head),
        )
        disabled = await assistants.create(
            owner_id=alice.id,
            name="Retired",
            knowledge_scope=KnowledgeScope.empty(),
            tool_allowlist=(),
            autonomy_level=AutonomyLevel.SUGGEST,
            backup_owner_id=bob.id,
        )
        await assistants.update(disabled.id, fields={"status": AssistantStatus.DISABLED})

        assistants_b = AssistantRepository(seed, tb.id)
        versions_b = AssistantVersionRepository(seed, tb.id)
        carol_ast = await assistants_b.create(
            owner_id=carol.id,
            name="Globex",
            knowledge_scope=KnowledgeScope.empty(),
            tool_allowlist=(),
            autonomy_level=AutonomyLevel.SUGGEST,
            backup_owner_id=None,
        )
        await assistants_b.update(carol_ast.id, fields={"status": AssistantStatus.PUBLISHED})
        head_b = await assistants_b.get(carol_ast.id)
        await versions_b.add(
            assistant_id=carol_ast.id,
            version=1,
            author_id=carol.id,
            config=config_from_assistant(head_b),
        )
        await seed.commit()
        return _Seeded(
            tenant_a=ta.id,
            tenant_b=tb.id,
            alice_id=alice.id,
            bob_id=bob.id,
            carol_id=carol.id,
            assistant_id=published.id,
            disabled_assistant_id=disabled.id,
            carol_assistant_id=carol_ast.id,
        )


@pytest.fixture
def app(
    sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> Iterator[FastAPI]:
    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with sessionmaker() as session:
            yield session

    application.dependency_overrides[get_db_session] = _override_session

    import app.main as main_module

    class _NoopStore:
        async def ensure_bucket(self) -> None:
            return None

    monkeypatch.setattr(main_module, "get_object_store", lambda: _NoopStore())
    # Stub the run-now Celery enqueue so no broker is touched.
    monkeypatch.setattr("app.api.v1.schedules.enqueue_run", lambda run_id, tenant_id: None)
    yield application
    application.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def _login(client: AsyncClient, email: str) -> str:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": _PASSWORD})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["access_token"])


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _create(
    client: AsyncClient, token: str, seeded: _Seeded, **overrides: object
) -> dict[str, object]:
    body: dict[str, object] = {
        "assistant_id": str(seeded.assistant_id),
        "cadence": {"cron": "0 8 * * *"},
        "timezone": _NY,
    }
    body.update(overrides)
    resp = await client.post("/api/v1/schedules", headers=_auth(token), json=body)
    assert resp.status_code == 201, resp.text
    return dict(resp.json())


# --- create -----------------------------------------------------------------


async def test_create_schedule_returns_next_run(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    body = await _create(client, token, seeded, input_params={"prompt": "Q3"})
    assert body["enabled"] is True
    assert body["next_run_at"] is not None
    assert body["overlap_policy"] == "skip"
    assert body["cadence"] == {"cron": "0 8 * * *"}


async def test_create_structured_cadence_round_trips(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    body = await _create(
        client,
        token,
        seeded,
        cadence={"structured": {"every": "week", "at": "09:30", "day_of_week": 1}},
    )
    assert body["cadence"]["structured"]["every"] == "week"
    assert body["cadence"]["structured"]["at"] == "09:30"


async def test_create_bad_cron_is_422(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.post(
        "/api/v1/schedules",
        headers=_auth(token),
        json={
            "assistant_id": str(seeded.assistant_id),
            "cadence": {"cron": "not a cron"},
            "timezone": _NY,
        },
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "invalid_cron"


async def test_create_unknown_timezone_is_422(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.post(
        "/api/v1/schedules",
        headers=_auth(token),
        json={
            "assistant_id": str(seeded.assistant_id),
            "cadence": {"cron": "0 8 * * *"},
            "timezone": "Not/AZone",
        },
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "invalid_timezone"


async def test_create_disabled_assistant_is_422(client: AsyncClient, seeded: _Seeded) -> None:
    """Scheduling a disabled assistant is rejected 422 (the mandatory negative)."""
    token = await _login(client, seeded.alice_email)
    resp = await client.post(
        "/api/v1/schedules",
        headers=_auth(token),
        json={
            "assistant_id": str(seeded.disabled_assistant_id),
            "cadence": {"cron": "0 8 * * *"},
            "timezone": _NY,
        },
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == "assistant_not_runnable"


async def test_create_cross_tenant_assistant_is_404(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.post(
        "/api/v1/schedules",
        headers=_auth(token),
        json={
            "assistant_id": str(seeded.carol_assistant_id),
            "cadence": {"cron": "0 8 * * *"},
            "timezone": _NY,
        },
    )
    assert resp.status_code == 404, resp.text


async def test_create_cadence_requires_exactly_one_form(
    client: AsyncClient, seeded: _Seeded
) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.post(
        "/api/v1/schedules",
        headers=_auth(token),
        json={
            "assistant_id": str(seeded.assistant_id),
            "cadence": {"cron": "0 8 * * *", "structured": {"every": "day", "at": "08:00"}},
            "timezone": _NY,
        },
    )
    assert resp.status_code == 422  # both forms present → contract oneOf violation


# --- auth negatives ---------------------------------------------------------


async def test_list_requires_auth(client: AsyncClient) -> None:
    resp = await client.get("/api/v1/schedules")
    assert resp.status_code == 401


async def test_create_requires_auth(client: AsyncClient, seeded: _Seeded) -> None:
    resp = await client.post(
        "/api/v1/schedules",
        json={
            "assistant_id": str(seeded.assistant_id),
            "cadence": {"cron": "0 8 * * *"},
            "timezone": _NY,
        },
    )
    assert resp.status_code == 401


# --- list / get / cross-tenant ---------------------------------------------


async def test_list_returns_only_callers_schedules(client: AsyncClient, seeded: _Seeded) -> None:
    alice = await _login(client, seeded.alice_email)
    created = await _create(client, alice, seeded)
    bob = await _login(client, seeded.bob_email)
    resp = await client.get("/api/v1/schedules", headers=_auth(bob))
    assert resp.status_code == 200
    ids = {item["id"] for item in resp.json()["items"]}
    assert created["id"] not in ids  # bob does not see alice's schedule


async def test_list_filters_by_enabled(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    on = await _create(client, token, seeded)
    off = await _create(client, token, seeded, cadence={"cron": "0 9 * * *"}, enabled=False)
    resp = await client.get("/api/v1/schedules?enabled=true", headers=_auth(token))
    ids = {item["id"] for item in resp.json()["items"]}
    assert on["id"] in ids
    assert off["id"] not in ids


async def test_get_cross_tenant_schedule_is_404(
    client: AsyncClient,
    seeded: _Seeded,
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    alice = await _login(client, seeded.alice_email)
    created = await _create(client, alice, seeded)
    carol = await _login(client, seeded.carol_email)
    resp = await client.get(
        f"/api/v1/schedules/{created['id']}",
        headers={**_auth(carol), "x-request-id": "req-schedule-cross-tenant"},
    )
    assert resp.status_code == 404  # existence non-disclosure (INV-1)
    denials = [
        event
        for event in durable_audit_ledger.events
        if event.resource_id == created["id"] and event.action == "permission.denied"
    ]
    assert len(denials) == 1
    assert denials[0].actor_id == seeded.carol_id
    assert denials[0].tenant_id == seeded.tenant_b
    assert denials[0].request_id == "req-schedule-cross-tenant"
    assert denials[0].outcome.value == "denied"


async def test_get_unknown_schedule_is_404(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    resp = await client.get(f"/api/v1/schedules/{uuid.uuid4()}", headers=_auth(token))
    assert resp.status_code == 404


# --- patch ------------------------------------------------------------------


async def test_patch_updates_cadence(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await _create(client, token, seeded)
    resp = await client.patch(
        f"/api/v1/schedules/{created['id']}",
        headers=_auth(token),
        json={"cadence": {"cron": "30 6 * * *"}},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["cadence"] == {"cron": "30 6 * * *"}


async def test_patch_empty_body_is_422(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await _create(client, token, seeded)
    resp = await client.patch(f"/api/v1/schedules/{created['id']}", headers=_auth(token), json={})
    assert resp.status_code == 422  # minProperties: 1


async def test_patch_bad_timezone_is_422(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await _create(client, token, seeded)
    resp = await client.patch(
        f"/api/v1/schedules/{created['id']}",
        headers=_auth(token),
        json={"timezone": "Also/Bogus"},
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "invalid_timezone"


# --- delete -----------------------------------------------------------------


async def test_delete_then_get_is_404(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await _create(client, token, seeded)
    resp = await client.delete(f"/api/v1/schedules/{created['id']}", headers=_auth(token))
    assert resp.status_code == 204
    resp = await client.get(f"/api/v1/schedules/{created['id']}", headers=_auth(token))
    assert resp.status_code == 404


# --- pause / resume ---------------------------------------------------------


async def test_pause_then_resume(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await _create(client, token, seeded)
    paused = await client.post(f"/api/v1/schedules/{created['id']}/pause", headers=_auth(token))
    assert paused.status_code == 200
    assert paused.json()["enabled"] is False
    assert paused.json().get("next_run_at") is None

    resumed = await client.post(f"/api/v1/schedules/{created['id']}/resume", headers=_auth(token))
    assert resumed.status_code == 200
    assert resumed.json()["enabled"] is True
    assert resumed.json()["next_run_at"] is not None


async def test_pause_is_idempotent(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await _create(client, token, seeded, enabled=False)
    resp = await client.post(f"/api/v1/schedules/{created['id']}/pause", headers=_auth(token))
    assert resp.status_code == 200
    assert resp.json()["enabled"] is False


# --- run-now ----------------------------------------------------------------


async def test_run_now_returns_202_and_run_id(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await _create(client, token, seeded)
    resp = await client.post(f"/api/v1/schedules/{created['id']}/run-now", headers=_auth(token))
    assert resp.status_code == 202, resp.text
    run_id = resp.json()["run_id"]
    # The run is now visible in the caller's run inbox.
    runs = await client.get(f"/api/v1/runs?schedule_id={created['id']}", headers=_auth(token))
    ids = {item["id"] for item in runs.json()["items"]}
    assert run_id in ids


@pytest.mark.parametrize("recovery", ["detail", "late_worker", "reaper", "audit_retry"])
async def test_run_now_times_out_without_worker_pickup(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    recovery: str,
) -> None:
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import update

    from app.core.config import get_settings
    from app.db import models
    from app.db.repositories import AuditEventRepository, RunRepository
    from app.domain.audit import AuditAction
    from app.domain.entities import RunStatus
    from app.services.audit import AuditSink
    from app.services.runs_service import execute_run
    from app.tasks.run_reaper import reap_stale_runs_async

    token = await _login(client, seeded.alice_email)
    alice = _auth(token)
    schedule = await _create(client, token, seeded)
    enqueued = await client.post(f"/api/v1/schedules/{schedule['id']}/run-now", headers=alice)
    assert enqueued.status_code == 202
    run_id = uuid.UUID(enqueued.json()["run_id"])
    path = f"/api/v1/runs/{run_id}"
    with monkeypatch.context() as configured:
        configured.setenv("RUN_QUEUE_TIMEOUT_SECONDS", "30")
        configured.setattr("app.db.session.get_sessionmaker", lambda settings=None: sessionmaker)
        get_settings.cache_clear()
        try:
            detail = (await client.get(path, headers=alice)).json()
            assert detail["status"] == "queued"
            created_at = datetime.fromisoformat(detail["created_at"]).replace(tzinfo=UTC)

            async with sessionmaker() as session:
                await session.execute(
                    update(models.Run)
                    .where(models.Run.id == run_id)
                    .values(created_at=datetime.now(UTC) - timedelta(minutes=1))
                )
                await session.commit()

            for email in (seeded.carol_email, seeded.bob_email):
                foreign = await client.get(path, headers=_auth(await _login(client, email)))
                assert foreign.status_code == 404
            async with sessionmaker() as session:
                stored = await RunRepository(session, seeded.tenant_a).get(run_id)
                assert stored is not None and stored.status == RunStatus.QUEUED

            if recovery == "late_worker":

                async def reject_late_claim(*args: object, **kwargs: object) -> None:
                    pytest.fail("an expired run reached the worker claim")

                configured.setattr(RunRepository, "mark_running", reject_late_claim)
                assert await execute_run(run_id, seeded.tenant_a) == RunStatus.FAILED
            elif recovery == "reaper":
                assert (await reap_stale_runs_async()).reaped == 1
            elif recovery == "audit_retry":
                with monkeypatch.context() as unavailable:
                    emit = AuditSink.emit

                    async def fail_finish_audit(self: AuditSink, **kwargs: object) -> object:
                        if kwargs["action"] == AuditAction.RUN_FINISHED:
                            raise RuntimeError("audit temporarily unavailable")
                        return await emit(self, **kwargs)

                    unavailable.setattr(AuditSink, "emit", fail_finish_audit)
                    with pytest.raises(RuntimeError, match="audit temporarily unavailable"):
                        await client.get(path, headers=alice)
                async with sessionmaker() as session:
                    stored = await RunRepository(session, seeded.tenant_a).get(run_id)
                    assert stored is not None and stored.status == RunStatus.QUEUED

            expired = await client.get(path, headers=alice)
            assert expired.status_code == 200
            body = expired.json()
            assert body["status"] == "failed"
            assert body["error"]["code"] == "queue_wait_timeout"
            assert "Run now" in body["error"]["message"]
            assert body["finished_at"] and "started_at" not in body
            assert body["steps"] == []
            assert (await client.get(path, headers=alice)).json() == body
            assert datetime.fromisoformat(detail["queue_timeout_at"]) == created_at + timedelta(
                seconds=30
            )
        finally:
            get_settings.cache_clear()

    async with sessionmaker() as session:
        events = await AuditEventRepository(session, seeded.tenant_a).list_recent(limit=100)
    finished = [e for e in events if e.resource_id == str(run_id) and e.action == "run.finished"]
    assert len(finished) == 1
    assert finished[0].actor_id is None
    assert finished[0].source_origin == "system"
    assert finished[0].metadata["error_code"] == "queue_wait_timeout"
    assert not any(e.resource_id == str(run_id) and e.action == "run.started" for e in events)


async def test_run_now_on_paused_schedule_is_409(client: AsyncClient, seeded: _Seeded) -> None:
    token = await _login(client, seeded.alice_email)
    created = await _create(client, token, seeded, enabled=False)
    resp = await client.post(f"/api/v1/schedules/{created['id']}/run-now", headers=_auth(token))
    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "schedule_paused"


async def test_run_now_cross_tenant_is_404(client: AsyncClient, seeded: _Seeded) -> None:
    alice = await _login(client, seeded.alice_email)
    created = await _create(client, alice, seeded)
    carol = await _login(client, seeded.carol_email)
    resp = await client.post(f"/api/v1/schedules/{created['id']}/run-now", headers=_auth(carol))
    assert resp.status_code == 404


async def test_no_digest_schedule_run_now_creates_single_inbox_delivery_in_api(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """End-to-end #583 repro: UI creates schedule with digest='none', runs now, checks inbox."""
    from datetime import UTC, datetime

    from app.db.repositories import AuditEventRepository, RunRepository
    from app.domain.entities import RunStatus
    from app.services.audit import AuditSink
    from app.services.run_delivery_service import deliver_run

    token = await _login(client, seeded.alice_email)
    created = await _create(
        client,
        token,
        seeded,
        delivery={"inbox": True, "digest": "none"},
    )
    run_now = await client.post(f"/api/v1/schedules/{created['id']}/run-now", headers=_auth(token))
    assert run_now.status_code == 202, run_now.text
    run_id = uuid.UUID(run_now.json()["run_id"])

    # Simulate worker reaching terminal and delivering the run (plus a duplicate retry).
    async with sessionmaker() as session:
        terminal = await RunRepository(session, seeded.tenant_a).mark_terminal(
            run_id,
            status=RunStatus.SUCCEEDED,
            finished_at=datetime.now(UTC),
            summary="No-digest report ready.",
        )
        assert terminal is not None
        audit = AuditSink(AuditEventRepository(session, seeded.tenant_a))
        await deliver_run(session, tenant_id=seeded.tenant_a, run=terminal, audit=audit)
        await deliver_run(session, tenant_id=seeded.tenant_a, run=terminal, audit=audit)
        await session.commit()

    inbox = await client.get("/api/v1/run-deliveries", headers=_auth(token))
    assert inbox.status_code == 200, inbox.text
    items = [item for item in inbox.json()["items"] if item["run_id"] == str(run_id)]
    assert len(items) == 1
    assert items[0]["kind"] == "inbox"
    assert items[0]["status"] == "delivered"
    assert items[0]["summary"] == "No-digest report ready."
