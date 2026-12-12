"""Spec 0049 — HTTP and independent application transactions."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from uuid import uuid4

import pytest
from sqlalchemy import text, update
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_settings_dep
from app.auth import hash_password, verify_access_token
from app.connectors.postgres import DirectReadFailure, PostgresConnector, RowPage
from app.core.config import get_settings
from app.core.errors import DependencyError
from app.db.models import QueryLease
from app.db.repositories import GroupRepository, TenantRepository, UserRepository
from app.domain.entities import Role
from app.services.query_governor import QueryGovernor
from tests import test_database_workspace_api as fixture
from tests._db_helpers import copy_sqlite_schema
from tests.test_database_workspace_api import BASE, QUERY, configure
from tests.test_saved_searches_api import _auth, _login

app = fixture.app
client = fixture.client


@pytest.fixture
async def sessionmaker(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    # These HTTP tests intentionally overlap request and audit transactions.
    # Give each session a real connection instead of sharing one SQLite handle.
    url = URL.create("sqlite+aiosqlite", database=str(tmp_path / "governor.sqlite3"))
    engine = create_async_engine(url)
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            await connection.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as db:
            tenant = await TenantRepository(db).create(name="Synthetic governor tenant")
            password = hash_password("devpassword")
            for email in ("alice@acme.test", "bob@acme.test"):
                await UserRepository(db, tenant.id).create(
                    email=email, password_hash=password, roles=[Role.MEMBER]
                )
        yield factory
    finally:
        await engine.dispose()


async def admin_for(sessionmaker, client, headers):
    member = verify_access_token(headers["Authorization"].split()[1], get_settings())
    async with sessionmaker.begin() as db:
        await UserRepository(db, member.tenant_id).create(
            email="admin@acme.test", password_hash=hash_password("devpassword"), roles=[Role.ADMIN]
        )
    return _auth(await _login(client, "admin@acme.test"))


async def test_pause_is_admin_tenant_scoped_and_fences_queued_reads(
    app, client, sessionmaker, monkeypatch
):
    headers = await configure(app, client)
    admin = await admin_for(sessionmaker, client, headers)
    url = BASE + "controls"
    patch = {"connection": "warehouse", "paused": True, "revision": 0}
    assert (await client.get(url)).status_code == 401
    assert (await client.get(url, headers=headers)).status_code == 403
    assert (await client.patch(url, headers=headers, json=patch)).status_code == 403
    assert (
        await client.patch(url, headers=admin, json={**patch, "connection": "foreign"})
    ).status_code == 404
    state = await client.get(url, headers=admin)
    assert state.json() == {"sources": [{**patch, "paused": False, "active": 0, "waiting": 0}]}
    assert state.headers["cache-control"] == "private, no-store"
    settings = app.dependency_overrides[get_settings_dep]()
    target = settings.direct_postgres_targets[0].model_copy(
        update={"max_concurrency": 1, "max_queue": 1}
    )
    app.dependency_overrides[get_settings_dep] = lambda: settings.model_copy(
        update={"direct_postgres_targets": (target,)}
    )
    calls = []
    started = asyncio.Event()

    async def read(self, **kwargs):
        calls.append(1)
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(PostgresConnector, "rows", read)

    async def post():
        return await client.post(BASE + "query", headers=headers, json=QUERY)

    first = asyncio.create_task(post())
    await asyncio.wait_for(started.wait(), 3)
    second = asyncio.create_task(post())
    async with asyncio.timeout(3):
        for _ in range(70):
            if (await client.get(url, headers=admin)).json()["sources"][0]["waiting"]:
                break
            await asyncio.sleep(0.03)
        else:
            pytest.fail("second request did not enter the queue")
    assert (await post()).json()["code"] == "direct_query_busy"
    result = await client.patch(url, headers=admin, json=patch)
    assert result.status_code == 200 and result.json()["revision"] == 1
    assert (await client.patch(url, headers=admin, json=patch)).json()[
        "code"
    ] == "database_control_stale"
    assert (await client.get(BASE + "catalog", headers=headers)).json() == {"sources": []}
    assert (await post()).status_code == 404
    for task in (first, second):
        assert (await asyncio.wait_for(task, 3)).json()["code"] == "database_stopped"
    assert calls == [1]
    assert (
        await client.patch(url, headers=admin, json={**patch, "paused": False, "revision": 1})
    ).status_code == 200
    assert (await client.get(BASE + "catalog", headers=headers)).json()["sources"]


async def test_stop_is_owner_scoped_idempotent_and_durable(app, client, sessionmaker, monkeypatch):
    headers = await configure(app, client)
    other = _auth(await _login(client, "bob@acme.test"))
    operation = {"operation_id": str(uuid4())}
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def read(self, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    monkeypatch.setattr(PostgresConnector, "rows", read)

    async def stop(actor):
        return await client.post(BASE + "cancel", headers=actor, json=operation)

    async def post():
        return await client.post(BASE + "query", headers=headers, json={**QUERY, **operation})

    assert (await stop(other)).json() == {"status": "requested"}
    task = asyncio.create_task(post())
    await asyncio.wait_for(started.wait(), 3)
    assert (await stop(other)).json() == {"status": "requested"}
    await asyncio.sleep(0.15)
    assert not cleaned.is_set()
    assert (await stop(headers)).json() == {"status": "requested"}
    result = await asyncio.wait_for(task, 3)
    assert result.status_code == 409 and cleaned.is_set()
    assert (await stop(headers)).json() == {"status": "settled"}
    assert (await post()).json()["code"] == "database_operation_conflict"
    async with sessionmaker() as db:
        logs = (
            await db.execute(
                text("SELECT * FROM audit_events WHERE resource_type='direct_postgres'")
            )
        ).all()
        assert str(logs).count("database_stopped") == 1
        assert "SELECT label" not in str(logs)
    operation["operation_id"] = str(uuid4())
    assert (await stop(headers)).json() == {"status": "requested"}
    assert (await post()).json()["code"] == "database_operation_conflict"


@pytest.mark.parametrize("level", ["actor", "tenant", "source"])
async def test_daily_limits_are_shared_across_clients(app, client, monkeypatch, level):
    headers = await configure(app, client)
    settings = app.dependency_overrides[get_settings_dep]()
    patch = {"direct_query_" + level + "_daily": 1}
    if level == "source":
        target = settings.direct_postgres_targets[0].model_copy(update={"max_daily": 1})
        patch = {"direct_postgres_targets": (target,)}
    app.dependency_overrides[get_settings_dep] = lambda: settings.model_copy(update=patch)
    reads = []

    async def read(self, **kwargs):
        reads.append(1)
        return RowPage((("test",),), has_more=False)

    monkeypatch.setattr(PostgresConnector, "rows", read)
    assert (await client.post(BASE + "query", headers=headers, json=QUERY)).status_code == 200
    denied = await client.post(BASE + "query", headers=headers, json=QUERY)
    assert denied.status_code == 503 and denied.json()["code"] == "database_daily_limit"
    assert len(reads) == 1


async def test_final_commit_rechecks_group_membership(app, client, sessionmaker, monkeypatch):
    headers = await configure(app, client)
    settings = app.dependency_overrides[get_settings_dep]()
    owner = verify_access_token(headers["Authorization"].split()[1], settings)
    group_id = uuid4()
    target = settings.direct_postgres_targets[0]
    view = target.views[0]
    group_grant = view.grants[0].model_copy(
        update={"users": frozenset(), "groups": frozenset({group_id})}
    )
    target = target.model_copy(
        update={"views": (view.model_copy(update={"grants": (group_grant,)}),)}
    )
    app.dependency_overrides[get_settings_dep] = lambda: settings.model_copy(
        update={"direct_postgres_targets": (target,)}
    )
    revoked = False

    async def memberships(self, user_id):
        return frozenset({group_id}) if user_id == owner.user_id and not revoked else frozenset()

    async def read(self, **kwargs):
        return RowPage((("withheld fixture cell",),), has_more=False)

    original = QueryGovernor.settle

    async def revoke_before_terminal(self, *args, **kwargs):
        nonlocal revoked
        revoked = True
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(GroupRepository, "group_ids_for_user", memberships)
    monkeypatch.setattr(PostgresConnector, "rows", read)
    monkeypatch.setattr(QueryGovernor, "settle", revoke_before_terminal)
    result = await client.post(BASE + "query", headers=headers, json=QUERY)
    assert result.status_code == 404
    assert "withheld fixture cell" not in result.text
    async with sessionmaker() as db:
        entries = (
            await db.execute(
                text(
                    "SELECT outcome, metadata FROM audit_events "
                    "WHERE resource_type='direct_postgres'"
                )
            )
        ).all()
    assert len(entries) == 1 and entries[0].outcome == "denied"
    assert "withheld fixture cell" not in str(entries)


async def test_stop_holds_capacity_and_terminal_audit_until_recovery(
    app, client, sessionmaker, monkeypatch
):
    headers = await configure(app, client)
    settings = app.dependency_overrides[get_settings_dep]()
    target = settings.direct_postgres_targets[0].model_copy(
        update={"max_concurrency": 1, "max_queue": 0}
    )
    app.dependency_overrides[get_settings_dep] = lambda: settings.model_copy(
        update={"direct_postgres_targets": (target,)}
    )
    operation = uuid4()
    source_started = asyncio.Event()
    source_confirmed = False
    disconnected_run = None

    async def read(self, **kwargs):
        nonlocal disconnected_run
        if disconnected_run is None:
            disconnected_run = kwargs["execution_id"]
            source_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                raise DirectReadFailure("database_cleanup_pending")
        return RowPage((("replacement",),), has_more=False)

    async def confirm(self, target, execution_id):
        assert execution_id == disconnected_run
        return source_confirmed

    monkeypatch.setattr(PostgresConnector, "rows", read)
    monkeypatch.setattr(PostgresConnector, "confirm_gone", confirm)

    async def stop():
        return await client.post(
            BASE + "cancel", headers=headers, json={"operation_id": str(operation)}
        )

    task = asyncio.create_task(
        client.post(BASE + "query", headers=headers, json={**QUERY, "operation_id": str(operation)})
    )
    try:
        await asyncio.wait_for(source_started.wait(), 3)
        assert (await stop()).json() == {"status": "requested"}
        interrupted = await asyncio.wait_for(task, 3)
        assert interrupted.status_code == 503
        assert interrupted.json()["code"] == "database_cleanup_pending"
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert (await stop()).json() == {"status": "requested"}
    async with sessionmaker.begin() as db:
        count = await db.scalar(
            text("SELECT count(*) FROM audit_events WHERE resource_type='direct_postgres'")
        )
        assert count == 0
        await db.execute(
            update(QueryLease)
            .where(QueryLease.operation == operation)
            .values(deadline=datetime.now(UTC) - timedelta(seconds=5))
        )
    assert (await client.post(BASE + "query", headers=headers, json=QUERY)).json()["code"] == (
        "direct_query_busy"
    )
    source_confirmed = True
    replacement = await client.post(BASE + "query", headers=headers, json=QUERY)
    assert replacement.status_code == 200 and replacement.json()["rows"] == [["replacement"]]
    assert (await stop()).json() == {"status": "settled"}
    assert (await stop()).json() == {"status": "settled"}
    async with sessionmaker() as db:
        count = await db.scalar(
            text(
                "SELECT count(*) FROM audit_events WHERE resource_type='direct_postgres'"
                " AND resource_id=:run"
            ),
            {"run": str(disconnected_run)},
        )
    assert count == 1


async def test_lost_commit_acknowledgment_cannot_publish_or_duplicate_audit(
    app, client, sessionmaker, monkeypatch
):
    headers = await configure(app, client)
    operation = uuid4()

    async def read(self, **kwargs):
        return RowPage((("content withheld after unknown commit",),), has_more=False)

    original_finish = QueryGovernor._finish
    original_commit = AsyncSession.commit

    async def mark_terminal(self, *args):
        await original_finish(self, *args)
        self.store.db.info["lose_terminal_acknowledgment"] = True

    async def lose_acknowledgment(self):
        await original_commit(self)
        if self.info.pop("lose_terminal_acknowledgment", False):
            raise DependencyError("Could not confirm query settlement.")

    monkeypatch.setattr(PostgresConnector, "rows", read)
    monkeypatch.setattr(QueryGovernor, "_finish", mark_terminal)
    monkeypatch.setattr(AsyncSession, "commit", lose_acknowledgment)

    request = {**QUERY, "operation_id": str(operation)}
    failed = await client.post(BASE + "query", headers=headers, json=request)
    assert failed.status_code == 503 and "content withheld" not in failed.text
    assert (await client.post(BASE + "query", headers=headers, json=request)).json()["code"] == (
        "database_operation_conflict"
    )
    stopped = await client.post(
        BASE + "cancel", headers=headers, json={"operation_id": str(operation)}
    )
    assert stopped.json() == {"status": "settled"}
    async with sessionmaker() as db:
        result = await db.execute(
            text(
                "SELECT a.metadata FROM query_leases q JOIN audit_events a "
                "ON replace(a.resource_id, '-', '') = q.id "
                "WHERE q.operation=:operation AND a.resource_type='direct_postgres'"
            ),
            {"operation": operation.hex},
        )
        audits = result.all()
    assert len(audits) == 1 and "content withheld" not in str(audits)


@pytest.mark.parametrize("fault", [TimeoutError, OSError])
async def test_driver_startup_failure_requires_remote_disappearance(
    app, client, sessionmaker, monkeypatch, fault
):
    headers = await configure(app, client)
    settings = app.dependency_overrides[get_settings_dep]()
    target = settings.direct_postgres_targets[0].model_copy(
        update={"max_concurrency": 1, "max_queue": 0}
    )
    app.dependency_overrides[get_settings_dep] = lambda: settings.model_copy(
        update={"direct_postgres_targets": (target,)}
    )
    operation = uuid4()
    started = []
    proof = []

    async def failed_start(self, target, name, deadline):
        started.append(name)
        raise fault("opaque startup fault")

    async def observe(self, target, name, deadline, **kwargs):
        proof.append(name)
        return False

    monkeypatch.setattr(PostgresConnector, "_open", failed_start)
    monkeypatch.setattr(PostgresConnector, "_observe_disappearance", observe)
    response = await client.post(
        BASE + "query", headers=headers, json={**QUERY, "operation_id": str(operation)}
    )
    assert response.status_code == 503 and response.json()["code"] == "database_cleanup_pending"
    assert proof == started and len(proof) == 1
    assert (await client.post(BASE + "query", headers=headers, json=QUERY)).json()["code"] == (
        "direct_query_busy"
    )
    assert (
        await client.post(BASE + "cancel", headers=headers, json={"operation_id": str(operation)})
    ).json() == {"status": "requested"}
    async with sessionmaker() as db:
        result = await db.execute(
            text(
                "SELECT q.state, a.resource_id FROM query_leases q LEFT JOIN audit_events a "
                "ON replace(a.resource_id, '-', '') = q.id "
                "WHERE q.operation=:operation"
            ),
            {"operation": operation.hex},
        )
        assert result.one() == ("pending", None)


async def test_expired_final_authorization_withholds_page_and_records_timeout(
    app, client, sessionmaker, monkeypatch
):
    headers = await configure(app, client)
    settings = app.dependency_overrides[get_settings_dep]()
    target = settings.direct_postgres_targets[0].model_copy(update={"timeout_seconds": 0.4})
    app.dependency_overrides[get_settings_dep] = lambda: settings.model_copy(
        update={"direct_postgres_targets": (target,)}
    )
    in_settlement = False
    checked = False
    original_settle = QueryGovernor.settle

    async def read(self, **kwargs):
        return RowPage((("fixture row past deadline",),), has_more=False)

    async def settle(self, outcome, *args, **kwargs):
        nonlocal in_settlement
        in_settlement = True
        return await original_settle(self, outcome, *args, **kwargs)

    async def memberships(self, user_id):
        nonlocal checked
        if in_settlement:
            checked = True
            await asyncio.sleep(2)
        return frozenset()

    monkeypatch.setattr(PostgresConnector, "rows", read)
    monkeypatch.setattr(GroupRepository, "group_ids_for_user", memberships)
    monkeypatch.setattr(QueryGovernor, "settle", settle)
    started = monotonic()
    answer = await client.post(BASE + "query", headers=headers, json=QUERY)
    assert checked
    assert answer.status_code == 503 and answer.json()["code"] == "direct_query_timeout"
    assert "fixture row past deadline" not in answer.text
    assert monotonic() - started < 1.5
    async with sessionmaker() as db:
        result = await db.execute(
            text("SELECT outcome, metadata FROM audit_events WHERE resource_type='direct_postgres'")
        )
        audit = result.one()
    assert audit.outcome == "error" and "direct_query_timeout" in audit.metadata
    assert "fixture row past deadline" not in audit.metadata
