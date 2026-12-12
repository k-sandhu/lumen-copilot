"""Opt-in PostgreSQL race, migration and RLS coverage on a disposable database."""

import asyncio
import os
from collections.abc import AsyncIterator
from time import perf_counter
from uuid import uuid4

import pytest
from alembic import command
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_db_session
from app.auth import Principal, mint_access_token
from app.core.config import get_settings
from app.db.repositories import TenantRepository, UserRepository
from app.domain.entities import Role
from app.main import create_app
from tests.test_db_migration import _alembic_config, _swap_db
from tests.test_shared_tasks_api import BASE

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("RUN_SHARED_TASKS_LIVE") != "1", reason="opt-in disposable PostgreSQL test"
    ),
]


async def test_task_migration_permissions_and_concurrent_edits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "lumentest_work_" + uuid4().hex
    role = "work_role_" + uuid4().hex
    url = os.environ["DATABASE_URL"]
    admin = create_async_engine(_swap_db(url, "postgres"), isolation_level="AUTOCOMMIT")
    target = _swap_db(url, name)
    db = create_async_engine(target)
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{name}"'))
            await conn.execute(text(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS'))
        with monkeypatch.context() as env:
            env.setenv("DATABASE_URL", target)
            get_settings.cache_clear()
            cfg = _alembic_config(target)
            await asyncio.to_thread(command.upgrade, cfg, "0059_shared_tasks")
            factory = async_sessionmaker(db, expire_on_commit=False)
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES "
                        f'IN SCHEMA public TO "{role}"'
                    )
                )
                ta = await TenantRepository(session).create(name="Tasks demo")
                tb = await TenantRepository(session).create(name="Tasks other")
                headers = []
                for tenant, email in (
                    (ta.id, "alice@acme.test"),
                    (ta.id, "bob@acme.test"),
                    (tb.id, "carol@globex.test"),
                ):
                    user = await UserRepository(session, tenant).create(
                        email=email, password_hash="fixture", roles=[Role.MEMBER]
                    )
                    # Exercise the real token verifier without the unrelated pre-login
                    # global user lookup (legacy RLS sentinel issue #644).
                    token = mint_access_token(Principal.from_user(user), get_settings())
                    headers.append({"Authorization": f"Bearer {token.token}"})

            async def scoped() -> AsyncIterator[AsyncSession]:
                async with factory() as session:
                    await session.execute(text(f'SET LOCAL ROLE "{role}"'))
                    yield session

            app = create_app()
            app.dependency_overrides[get_db_session] = scoped
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                owner, peer, other = headers
                team = await client.post(
                    BASE, headers=owner, json={"kind": "team", "name": "Sprint"}
                )
                assert team.status_code == 201, team.text
                path = BASE + "/" + team.json()["id"]
                roster = await client.post(
                    path + "/members", headers=owner, json={"email": "bob@acme.test", "version": 1}
                )
                assert roster.status_code == 200, roster.text
                member = next(
                    m["id"] for m in roster.json()["members"] if m["email"] == "bob@acme.test"
                )
                created = await client.post(
                    path + "/tasks", headers=peer, json={"title": "Original"}
                )
                assert created.status_code == 201, created.text
                detail = path + "/tasks/" + created.json()["id"]
                assert (await client.get(detail, headers=other)).status_code == 404
                updates = await asyncio.gather(
                    *(
                        client.patch(detail, headers=actor, json={"title": title, "version": 1})
                        for actor, title in ((owner, "Owner edit"), (peer, "Member edit"))
                    )
                )
                assert sorted(r.status_code for r in updates) == [200, 409]
                read = await client.get(detail, headers=peer)
                assert read.json() == next(r.json() for r in updates if r.status_code == 200)
                async with db.begin() as conn:
                    await conn.execute(
                        text(
                            "INSERT INTO work_tasks "
                            "(id,tenant_id,list_id,assignee_id,title,notes,version) "
                            "SELECT gen_random_uuid(),tenant_id,list_id,assignee_id,"
                            "'Example '||i,'',1 "
                            "FROM work_tasks CROSS JOIN generate_series(1,2000) i WHERE id=:id"
                        ),
                        {"id": created.json()["id"]},
                    )
                start = perf_counter()
                page = await client.get(path + "/tasks?mine=true&limit=100", headers=peer)
                assert len(page.json()["items"]) == 100 and page.json()["next_cursor"]
                print(f"100 of 2001 tasks via ASGI in {1000*(perf_counter()-start):.1f} ms")
                # Either assignment wins the list lock and succeeds, or removal
                # increments the task revision before that stale edit arrives.
                remove, assign = await asyncio.gather(
                    client.delete(path + "/members/" + member + "?version=2", headers=owner),
                    client.patch(
                        detail,
                        headers=owner,
                        json={"version": 2, "assignee_id": roster.json()["owner_id"]},
                    ),
                )
                assert assign.status_code in {200, 409}, assign.text
                assert remove.status_code == 200, remove.text
                assert (
                    await client.patch(detail, headers=peer, json={"version": 2, "done": True})
                ).status_code == 404
                assert (
                    await client.get(
                        path + "/tasks", headers=peer, params={"cursor": page.json()["next_cursor"]}
                    )
                ).status_code == 404
                current = (await client.get(detail, headers=owner)).json()
                assert (
                    current["version"] == 3 and current["assignee_id"] == roster.json()["owner_id"]
                )
                async with db.begin() as conn:
                    await conn.execute(text(f'SET LOCAL ROLE "{role}"'))
                    await conn.execute(
                        text("SELECT set_config('app.tenant_id',:tenant,true)"),
                        {"tenant": str(tb.id)},
                    )
                    for table in ("work_tasks", "task_lists", "task_list_members"):
                        assert await conn.scalar(text(f"SELECT count(*) FROM {table}")) == 0
            await asyncio.to_thread(command.downgrade, cfg, "0058_home_layout")
            async with db.begin() as conn:
                assert await conn.scalar(text("SELECT to_regclass('work_tasks')")) is None
    finally:
        get_settings.cache_clear()
        await db.dispose()
        try:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
                await conn.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
        finally:
            await admin.dispose()
