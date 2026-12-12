"""Exercise both system reads and ordinary tenant DML under forced RLS (#644)."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.db.repositories import (
    CollectionRepository,
    DocumentUploadReconcileRepository,
    DocumentUploadRepository,
    TenantRepository,
    UserLookupRepository,
    UserRepository,
)
from app.db.tenant_context import bind_bypass, bind_tenant
from app.domain.entities import Role
from tests.test_db_migration import _alembic_config, _swap_db


def test_sentinel_upgrade_replaces_only_existing_predicates(
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _alembic_config("postgresql+asyncpg://fixture:fixture@localhost/lumentest")
    command.upgrade(config, "0058_home_layout:0059_rls_sentinel", sql=True)
    sql = capsys.readouterr().out.lower()
    assert sql.count("alter policy rls_") == 40
    assert sql.count("nullif(nullif(") == 80
    assert "disable row level" not in sql and "grant " not in sql
    assert "rls_embedding_legacy_archive_0044" not in sql
    command.downgrade(config, "0059_rls_sentinel:0058_home_layout", sql=True)
    original = capsys.readouterr().out.lower()
    assert original.count("alter policy rls_") == 40 and "nullif" not in original


@pytest.mark.live
@pytest.mark.skipif(os.getenv("RUN_RLS_SENTINEL_LIVE") != "1", reason="isolated Postgres only")
async def test_real_restricted_discovery_and_tenant_dml(monkeypatch: pytest.MonkeyPatch) -> None:
    dbname = "lumentest_rls_" + uuid4().hex
    role = "rls_fixture_" + uuid4().hex
    base = os.environ["DATABASE_URL"]
    admin = create_async_engine(_swap_db(base, "postgres"), isolation_level="AUTOCOMMIT")
    url = _swap_db(base, dbname)
    db = create_async_engine(url)
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{dbname}"'))
            await conn.execute(text(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS'))
        with monkeypatch.context() as env:
            env.setenv("DATABASE_URL", url)
            get_settings.cache_clear()
            config = _alembic_config(url)
            await asyncio.to_thread(command.upgrade, config, "0059_rls_sentinel")
            factory = async_sessionmaker(db, expire_on_commit=False)
            now = datetime.now(UTC)
            async with factory.begin() as seed:
                await seed.execute(
                    text(
                        "GRANT SELECT, INSERT, UPDATE, DELETE ON users, document_uploads, "
                        f'collections TO "{role}"'
                    )
                )
                tenants = []
                for index in range(2):
                    tid = (await TenantRepository(seed).create(name=f"Fixture {index}")).id
                    tenants.append(tid)
                    owner = await UserRepository(seed, tid).create(
                        email=f"user{index}@example.test", password_hash="test", roles=[Role.MEMBER]
                    )
                    space = await CollectionRepository(seed, tid).create(
                        owner_id=owner.id, name="Fixture"
                    )
                    await DocumentUploadRepository(seed, tid).create(
                        upload_id=uuid4(),
                        document_id=uuid4(),
                        owner_id=owner.id,
                        collection_id=space.id,
                        filename="test.txt",
                        mime_type="text/plain",
                        size_bytes=8,
                        storage_key=str(uuid4()),
                        provider_upload_id=str(uuid4()),
                        part_size_bytes=5 * 1024**2,
                        part_count=1,
                        expires_at=now - timedelta(minutes=5),
                    )
            async with db.connect() as conn:
                await conn.execute(text(f'SET ROLE "{role}"'))
                flags = await conn.execute(
                    text("SELECT rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user")
                )
                assert flags.one() == (False, False)
                await conn.commit()
                async with AsyncSession(conn) as session:
                    await bind_bypass(session)
                    rows = await DocumentUploadReconcileRepository(session).list_expired(
                        now=now, limit=5
                    )
                    assert {row.tenant_id for row in rows} == set(tenants)
                    assert await UserLookupRepository(session).find_by_email("user0@example.test")
                    await session.commit()
                    assert await session.scalar(text("SELECT count(*) FROM users")) == 0
                    await bind_tenant(session, tenants[1])
                    assert list(await session.scalars(text("SELECT tenant_id FROM users"))) == [
                        tenants[1]
                    ]
                    changed = await session.scalars(
                        text("UPDATE collections SET name='Scoped' RETURNING tenant_id")
                    )
                    assert list(changed) == [tenants[1]]
                    # An otherwise visible row cannot be moved to another tenant.
                    with pytest.raises(DBAPIError) as denied:
                        async with session.begin_nested():
                            await session.execute(
                                text("UPDATE collections SET tenant_id=:other"),
                                {"other": tenants[0]},
                            )
                    assert getattr(denied.value.orig, "sqlstate", None) == "42501"
                    gone = await session.scalars(
                        text("DELETE FROM document_uploads RETURNING tenant_id")
                    )
                    assert list(gone) == [tenants[1]]
                    await session.commit()
                    await bind_bypass(session)
                    assert list(
                        await session.scalars(text("SELECT tenant_id FROM document_uploads"))
                    ) == [tenants[0]]
                    assert (
                        await session.scalar(
                            text("SELECT count(*) FROM collections WHERE name='Fixture'")
                        )
                        == 1
                    )
                    await session.commit()
                await conn.execute(text("RESET ROLE"))
                await conn.commit()
                assert (
                    await conn.scalar(
                        text(
                            "SELECT count(*) FROM pg_policies WHERE schemaname='public' "
                            "AND qual LIKE '%NULLIF%' AND with_check LIKE '%NULLIF%'"
                        )
                    )
                    == 41
                )
            await asyncio.to_thread(command.downgrade, config, "0058_home_layout")
            await asyncio.to_thread(command.upgrade, config, "0059_rls_sentinel")
    finally:
        get_settings.cache_clear()
        await db.dispose()
        try:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)'))
                await conn.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
        finally:
            await admin.dispose()
