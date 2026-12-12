"""Migration 0063 preserves vault data and forces tenant isolation in PostgreSQL."""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import DatabaseCatalogSource, Secret
from app.db.repositories import TenantRepository, UserRepository
from app.db.tenant_context import bind_tenant
from app.domain.entities import Role
from tests.test_db_migration import _alembic_config

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("RUN_DATABASE_CATALOG_MIGRATION") != "1",
        reason="Requires the disposable database-catalog application fixture.",
    ),
]


async def test_catalog_migration_rls_and_encrypted_secret_downgrade() -> None:
    url = make_url(os.environ["DATABASE_URL"])
    assert (url.host, url.database, url.username) == (
        "127.0.0.1",
        "lumentest_catalog_app",
        "fixture_admin",
    )
    administrator = create_async_engine(url)
    restricted = create_async_engine(
        url.set(username="catalog_fixture_user", password="catalog_rls_fixture_only"),
    )
    migrations = _alembic_config(url.render_as_string(hide_password=False))
    secret_id = uuid4()
    try:
        await asyncio.to_thread(command.upgrade, migrations, "0063_database_catalog")
        factories = async_sessionmaker(administrator, expire_on_commit=False)
        async with factories.begin() as session:
            a = (await TenantRepository(session).create(name="Fixture A")).id
            b = (await TenantRepository(session).create(name="Fixture B")).id
            user = await UserRepository(session, a).create(
                email=f"catalog-rls-{uuid4().hex}@example.test",
                password_hash="unused",
                roles=[Role.ADMIN],
            )
            session.add(
                Secret(
                    id=secret_id,
                    tenant_id=a,
                    owner_id=user.id,
                    name="Synthetic credential",
                    kind="postgres_read",
                    ciphertext=b"sealed fixture",
                    nonce=b"fixture-nonce",
                    key_version=1,
                    hint="****",
                    created_by=user.id,
                )
            )
            await session.flush()
            session.add(
                DatabaseCatalogSource(
                    tenant_id=a,
                    name="Fixture",
                    policy_alias="sales",
                    policy_generation=1,
                    secret_ref=secret_id,
                    revision=1,
                    state="ready",
                    catalog={},
                )
            )
            await session.execute(
                text(
                    "CREATE ROLE catalog_fixture_user LOGIN PASSWORD 'catalog_rls_fixture_only' "
                    "NOSUPERUSER NOBYPASSRLS"
                )
            )
            await session.execute(
                text(
                    "GRANT SELECT, INSERT ON database_catalog_sources, "
                    "database_catalog_probe_gates TO catalog_fixture_user"
                )
            )
        async with async_sessionmaker(restricted)() as session:
            assert await session.scalar(text("SELECT current_user")) == "catalog_fixture_user"
            assert await session.scalar(text("SELECT count(*) FROM database_catalog_sources")) == 0
            await bind_tenant(session, a)
            assert await session.scalar(text("SELECT count(*) FROM database_catalog_sources")) == 1
            await session.rollback()
            await bind_tenant(session, b)
            assert await session.scalar(text("SELECT count(*) FROM database_catalog_sources")) == 0
            async with session.begin_nested() as savepoint:
                with pytest.raises(DBAPIError) as denied:
                    await session.execute(
                        text(
                            "INSERT INTO database_catalog_probe_gates (tenant_id, next_probe_at) "
                            "VALUES (:foreign, now())"
                        ),
                        {"foreign": a},
                    )
                assert denied.value.orig.sqlstate == "42501"
                await savepoint.rollback()
    finally:
        await restricted.dispose()
        async with administrator.begin() as connection:
            await connection.execute(
                text(
                    "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE "
                    "rolname='catalog_fixture_user') THEN DROP OWNED BY catalog_fixture_user; "
                    "DROP ROLE catalog_fixture_user; END IF; END $$"
                )
            )
        await asyncio.to_thread(command.downgrade, migrations, "0062_query_governor")
        async with administrator.connect() as connection:
            tables = await connection.run_sync(lambda sync: inspect(sync).get_table_names())
            assert "database_catalog_sources" not in tables
            assert "database_catalog_probe_gates" not in tables
            record = (
                await connection.execute(
                    text("SELECT kind, ciphertext FROM secrets WHERE id=:key"), {"key": secret_id}
                )
            ).one()
            assert record == ("other", b"sealed fixture")
        await administrator.dispose()
