"""Spec 0049 round trip against two disposable PostgreSQL servers."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import UUID, uuid4

import asyncpg
import pytest
from alembic import command
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_db_session, get_settings_dep
from app.auth import mint_access_token
from app.auth.principal import Principal
from app.core.config import get_settings
from app.core.direct_postgres_settings import DirectPostgresTarget
from app.db.models import QueryLease
from app.db.repositories import GroupRepository, TenantRepository, UserRepository
from app.db.tenant_context import bind_tenant
from app.domain.entities import AuditOutcome, Role
from app.main import create_app
from app.services.query_governor import QueryGovernor
from tests import test_direct_postgres_live as pg
from tests.test_database_workspace_api import BASE, QUERY
from tests.test_db_migration import _alembic_config

direct_fixture = pg.direct_fixture
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("DIRECT_QUERY_GOVERNOR_LIVE") != "1",
        reason="Requires both disposable PostgreSQL fixtures.",
    ),
]
_APP_DB = "lumentest_query_governor_app"
_APP_ROLE = "governor_client"


def _target(tenant: UUID, user: UUID, *, slow: bool) -> DirectPostgresTarget:
    prototype = pg._live_target()
    view = prototype.views[0]
    grant = view.grants[0].model_copy(update={"users": frozenset({user})})
    view = view.model_copy(update={"grants": (grant,)})
    views = (view,)
    if slow:
        views += (view.model_copy(update={"alias": "slow_sales", "relation": "slow_sales"}),)
    return prototype.model_copy(
        update={
            "alias": "warehouse" if slow else "other",
            "tenant_id": tenant,
            "source_principals": {user: "source-reader"},
            "views": views,
            "max_concurrency": 1,
            "max_queue": 1,
            "max_daily": 2,
            "timeout_seconds": 8,
        }
    )


async def test_database_governor_across_real_pools_and_source_sessions(
    direct_fixture: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = make_url(os.environ["DATABASE_URL"])
    assert (url.host, url.database, url.username) == ("127.0.0.1", _APP_DB, "fixture_admin")
    assert url.port != pg._FIXTURE_PORT
    admin = create_async_engine(url)
    restricted = url.set(username=_APP_ROLE, password="governor_role_fixture_only")
    db = create_async_engine(restricted, pool_size=4)
    migrations = _alembic_config(url.render_as_string(hide_password=False))
    try:
        async with admin.begin() as connection:
            assert await connection.scalar(text("SELECT current_database()")) == _APP_DB
        await asyncio.to_thread(command.upgrade, migrations, "0062_query_governor")
        async with admin.begin() as connection:
            await connection.execute(
                text(
                    "CREATE ROLE governor_client LOGIN PASSWORD 'governor_role_fixture_only' "
                    "NOSUPERUSER NOBYPASSRLS"
                )
            )
            await connection.execute(
                text(
                    "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
                    "IN SCHEMA public TO governor_client"
                )
            )
        elevated = async_sessionmaker(admin, expire_on_commit=False)
        async with elevated.begin() as session:
            tenant_a = (await TenantRepository(session).create(name="Synthetic A")).id
            tenant_b = (await TenantRepository(session).create(name="Synthetic B")).id
            user_a = await UserRepository(session, tenant_a).create(
                email="governor-a@example.test", password_hash="unused", roles=[Role.ADMIN]
            )
            user_b = await UserRepository(session, tenant_b).create(
                email="governor-b@example.test", password_hash="unused", roles=[Role.ADMIN]
            )
        a = _target(tenant_a, user_a.id, slow=True)
        b = _target(tenant_b, user_b.id, slow=False)
        for new, old in ((tenant_a, pg.TENANT), (tenant_b, UUID(int=88))):
            await direct_fixture.execute(
                "UPDATE reporting.raw_sales SET tenant_key=$1 WHERE tenant_key=$2",
                str(new),
                str(old),
            )
        settings = get_settings().model_copy(
            update={
                "direct_postgres_targets": (a, b),
                "database_url": restricted.render_as_string(hide_password=False),
            }
        )
        connector = pg.LocalFixtureConnector(settings.database_url)
        monkeypatch.setattr("app.services.database_workspace._connector", lambda _: connector)
        sessions = async_sessionmaker(db, expire_on_commit=False)

        async def session_for_request() -> AsyncIterator[AsyncSession]:
            async with sessions() as session:
                yield session

        app = create_app(settings)
        app.dependency_overrides[get_db_session] = session_for_request
        app.dependency_overrides[get_settings_dep] = lambda: settings
        auth_a, auth_b = (
            {
                "Authorization": "Bearer "
                + mint_access_token(Principal.from_user(user), settings).token
            }
            for user in (user_a, user_b)
        )

        async with (
            AsyncClient(transport=ASGITransport(app), base_url="http://test") as client,
            AsyncClient(transport=ASGITransport(app), base_url="http://test") as peer,
        ):
            token, waiting_token = uuid4(), uuid4()

            async def query(token: UUID, alias: str = "warehouse", *, blocked: bool = False):
                view = "slow_sales" if blocked else "sales"
                return await client.post(
                    BASE + "query",
                    headers=auth_a if alias == "warehouse" else auth_b,
                    json={
                        **QUERY,
                        "connection": alias,
                        "operation_id": str(token),
                        "view": view,
                        "statement": "SELECT amount FROM " + view,
                        "limit": 1,
                    },
                )

            async def stop(token: UUID, headers: dict[str, str] = auth_a):
                return await peer.post(
                    BASE + "cancel", headers=headers, json={"operation_id": str(token)}
                )

            async def session_state(run: UUID, *, active: bool = False) -> bool:
                return bool(
                    await direct_fixture.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE application_name=$1 "
                        "AND (NOT $2::bool OR state='active'))",
                        f"lumen-direct-{run.hex}",
                        active,
                    )
                )

            async def active_run(operation, task) -> UUID:
                async with asyncio.timeout(5):
                    while True:
                        if task.done():
                            pytest.fail(
                                f"source returned before session was observed: {task.result().text}"
                            )
                        async with elevated() as session:
                            run = await session.scalar(
                                text(
                                    "SELECT id FROM query_leases "
                                    "WHERE operation=:operation AND state='active'"
                                ),
                                {"operation": operation},
                            )
                        if run is not None and await session_state(run, active=True):
                            return run
                        await asyncio.sleep(0.02)

            first = asyncio.create_task(query(token, blocked=True))
            waiting = None
            try:
                run = await active_run(token, first)
                waiting = asyncio.create_task(query(waiting_token))
                async with asyncio.timeout(4):
                    while True:
                        controls = await peer.get(BASE + "controls", headers=auth_a)
                        assert controls.status_code == 200, controls.text
                        if controls.json()["sources"][0]["waiting"]:
                            break
                        await asyncio.sleep(0.03)
                assert (await query(uuid4())).json()["code"] == "direct_query_busy"
                assert (await stop(token, auth_b)).json() == {"status": "requested"}
                assert await session_state(run, active=True)
                foreign = await query(uuid4(), "other")
                assert foreign.status_code == 200, foreign.text
                assert foreign.json()["rows"] == [["99.0000"]]
                start = monotonic()
                assert (await stop(token)).json() == {"status": "requested"}
                ended = await asyncio.wait_for(first, 3)
                assert ended.status_code == 409 and ended.json()["code"] == "database_stopped"
                assert not await session_state(run)
                assert monotonic() - start < 3
                print(f"Owner Stop to disappearance: {1000 * (monotonic() - start):.0f} ms")
                assert (await stop(token)).json() == {"status": "settled"}
                result = await asyncio.wait_for(waiting, 6)
                assert result.status_code == 200, result.text
                assert result.json()["rows"] == [["12.3400"]]
            finally:
                for task in (first, waiting):
                    if task is not None and not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

            async with sessions() as session:
                assert await session.scalar(text("SELECT current_user")) == _APP_ROLE
                assert await session.scalar(text("SELECT count(*) FROM query_leases")) == 0
                await bind_tenant(session, tenant_b)
                assert (
                    await session.scalar(
                        text("SELECT count(*) FROM query_leases WHERE tenant_id=:tenant"),
                        {"tenant": tenant_a},
                    )
                    == 0
                )
                async with session.begin_nested() as savepoint:
                    with pytest.raises(DBAPIError) as denied:
                        await session.execute(
                            text(
                                "INSERT INTO query_controls (id,tenant_id,source,paused,revision) "
                                "VALUES (gen_random_uuid(),:foreign,'warehouse',true,1)"
                            ),
                            {"foreign": tenant_a},
                        )
                    assert denied.value.orig.sqlstate == "42501"
                    await savepoint.rollback()

            daily = await query(uuid4())
            assert daily.status_code == 503 and daily.json()["code"] == "database_daily_limit"
            lost, abandoned = uuid4(), uuid4()
            yesterday = datetime.now(UTC).replace(
                hour=0, minute=0, second=0, microsecond=0
            ) - timedelta(seconds=1)
            async with elevated.begin() as session:
                await session.execute(
                    text(
                        "UPDATE query_leases SET started_at=:past WHERE tenant_id=:tenant "
                        "AND started_at IS NOT NULL"
                    ),
                    {"past": yesterday, "tenant": tenant_a},
                )
                session.add(
                    QueryLease(
                        id=abandoned,
                        tenant_id=tenant_a,
                        owner_id=user_a.id,
                        operation=lost,
                        source=a.alias,
                        generation=a.generation,
                        revision=0,
                        state="active",
                        deadline=datetime.now(UTC) - timedelta(seconds=10),
                        started_at=yesterday,
                        request_id="synthetic-process-loss",
                        source_ip="127.0.0.1",
                        statement_digest="a" * 64,
                        parameters_digest="b" * 64,
                    )
                )
            live = await asyncpg.connect(
                host=a.host,
                port=a.port,
                database=a.database,
                user=a.role,
                password=a.password.get_secret_value(),
                ssl=False,
                timeout=2,
                server_settings={"application_name": f"lumen-direct-{abandoned.hex}"},
            )
            settings = settings.model_copy(
                update={"direct_postgres_targets": (a.model_copy(update={"max_queue": 0}), b)}
            )
            try:
                assert (await query(uuid4())).json()["code"] == "direct_query_busy"
                assert (await stop(lost)).json() == {"status": "requested"}
                assert await session_state(abandoned)
                async with elevated() as session:
                    assert (
                        await session.scalar(
                            text(
                                "SELECT count(*) FROM audit_events "
                                "WHERE resource_type='direct_postgres' AND resource_id=:run"
                            ),
                            {"run": str(abandoned)},
                        )
                        == 0
                    )
            finally:
                await live.close(timeout=2)

            after = await query(uuid4())
            assert after.status_code == 200, after.text
            assert after.json()["rows"] == [["12.3400"]]
            assert (await stop(lost)).json() == {"status": "settled"}
            assert (await stop(lost)).json() == {"status": "settled"}

            pause_token = uuid4()
            during_pause = asyncio.create_task(query(pause_token, blocked=True))
            try:
                paused_run = await active_run(pause_token, during_pause)
                controls = {"connection": a.alias, "paused": True, "revision": 0}
                changed = await peer.patch(BASE + "controls", headers=auth_a, json=controls)
                assert changed.status_code == 200 and changed.json()["revision"] == 1
                rejected = await query(uuid4())
                assert rejected.status_code == 404
                no_sources = await peer.get(BASE + "catalog", headers=auth_a)
                assert no_sources.json()["sources"] == []
                terminal_pause = await asyncio.wait_for(during_pause, 3)
                assert terminal_pause.json()["code"] == "database_stopped"
                assert not await session_state(paused_run)
                stale_resume = await peer.patch(
                    BASE + "controls", headers=auth_a, json={**controls, "paused": False}
                )
                assert stale_resume.json()["code"] == "database_control_stale"
                resumed = await peer.patch(
                    BASE + "controls",
                    headers=auth_a,
                    json={**controls, "paused": False, "revision": 1},
                )
                assert resumed.status_code == 200 and resumed.json()["revision"] == 2
            finally:
                if not during_pause.done():
                    during_pause.cancel()
                    await asyncio.gather(during_pause, return_exceptions=True)

            # Interrupt a real application SQL statement within final grants
            # and require successful terminal accounting in a fresh transaction.
            final_check_entered = False
            expires = uuid4()
            settings = settings.model_copy(
                update={
                    "direct_postgres_targets": (
                        a,
                        b.model_copy(update={"timeout_seconds": 0.8}),
                    )
                }
            )
            original_memberships = GroupRepository.group_ids_for_user
            original_settle = QueryGovernor.settle
            finalizing = False

            async def mark_finalization(self, outcome, *args, **kwargs):
                nonlocal finalizing
                finalizing = outcome == AuditOutcome.ALLOWED
                return await original_settle(self, outcome, *args, **kwargs)

            async def delay_memberships(self, user_id):
                nonlocal final_check_entered
                if finalizing and user_id == user_b.id:
                    final_check_entered = True
                    await self._session.execute(text("SELECT pg_sleep(2)"))
                return await original_memberships(self, user_id)

            with monkeypatch.context() as patch:
                patch.setattr(QueryGovernor, "settle", mark_finalization)
                patch.setattr(GroupRepository, "group_ids_for_user", delay_memberships)
                late = await query(expires, "other")
            assert final_check_entered
            assert late.status_code == 503 and late.json()["code"] == "direct_query_timeout"
            assert "99.0000" not in late.text
            assert (await stop(expires, auth_b)).json() == {"status": "settled"}

            async with elevated() as session:
                expired = (
                    await session.execute(
                        text(
                            "SELECT a.outcome, a.metadata FROM query_leases q JOIN audit_events a "
                            "ON a.resource_id=q.id::text WHERE q.operation=:operation"
                        ),
                        {"operation": expires},
                    )
                ).one()
                assert expired.outcome == "error"
                assert expired.metadata["reason"] == "direct_query_timeout"
                terminal = (
                    await session.execute(
                        text(
                            "SELECT resource_id, metadata FROM audit_events "
                            "WHERE resource_type='direct_postgres' AND resource_id IN (:run,:lost)"
                        ),
                        {"run": str(run), "lost": str(abandoned)},
                    )
                ).all()
            assert sorted(row.resource_id for row in terminal) == sorted(map(str, (run, abandoned)))
            for entry in terminal:
                assert entry.metadata["reason"] == "database_stopped"
                assert len(entry.metadata["statement_digest"]) == 64
                assert len(entry.metadata["parameters_digest"]) == 64
                assert "SELECT amount" not in str(entry.metadata)
                assert "warehouse" not in str(entry.metadata)
            assert (
                await direct_fixture.fetchval(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE application_name LIKE 'lumen-direct-%'"
                )
                == 0
            )
    finally:
        await db.dispose()
        async with admin.begin() as connection:
            await connection.execute(
                text(
                    "DO $$ BEGIN IF EXISTS "
                    "(SELECT 1 FROM pg_roles WHERE rolname='governor_client') "
                    "THEN DROP OWNED BY governor_client; DROP ROLE governor_client; END IF; END $$"
                )
            )
        await admin.dispose()
        await asyncio.to_thread(command.downgrade, migrations, "0061_sandbox_artifact_links")
