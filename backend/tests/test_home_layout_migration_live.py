"""Apply and roll back the Home layout revision against an isolated Postgres database."""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.errors import NotFoundError
from app.db.repositories import UserPreferenceRepository
from tests.test_db_migration import _alembic_config, _swap_db
from tests.test_home_layout_preferences import _seed

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("RUN_HOME_LAYOUT_LIVE") != "1", reason="opt-in Home layout migration test"
    ),
]
_PARENT = "0057_message_history_index"
_HEAD = "0058_home_layout"


async def test_postgres_home_layout_upgrade_concurrent_write_and_downgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = f"lumen_home_layout_{uuid4().hex}"
    base_url = os.environ["DATABASE_URL"]
    admin = create_async_engine(_swap_db(base_url, "postgres"), isolation_level="AUTOCOMMIT")
    temp_url = _swap_db(base_url, database)
    engine = create_async_engine(temp_url)
    try:
        async with admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{database}"'))
        with monkeypatch.context() as env:
            env.setenv("DATABASE_URL", temp_url)
            get_settings.cache_clear()
            cfg = _alembic_config(temp_url)
            await asyncio.to_thread(command.upgrade, cfg, _PARENT)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory.begin() as seed:
                accounts = await _seed(seed)
                await seed.execute(
                    text(
                        "INSERT INTO user_preferences "
                        "(id, tenant_id, user_id, default_model, custom_instructions) "
                        "VALUES (:id, :tenant, :user, 'legacy/model', 'Keep these instructions.')"
                    ),
                    {"id": uuid4(), "tenant": accounts.alice.tenant_id, "user": accounts.alice.id},
                )

            snapshot = text(
                "SELECT id, tenant_id, user_id, default_model, custom_instructions, "
                "created_at, updated_at FROM user_preferences WHERE user_id = :user"
            )
            params = {"user": accounts.alice.id}
            async with engine.connect() as connection:
                legacy = (await connection.execute(snapshot, params)).one()
            await asyncio.to_thread(command.upgrade, cfg, _HEAD)
            async with engine.connect() as connection:
                assert (await connection.execute(snapshot, params)).one() == legacy
                assert (
                    await connection.scalar(
                        text(
                            "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class "
                            "WHERE oid = 'user_preferences'::regclass"
                        )
                    )
                    is True
                )
                assert (
                    await connection.scalar(text("SELECT version_num FROM alembic_version"))
                    == _HEAD
                )

            async with factory.begin() as session:
                repo = UserPreferenceRepository(session, accounts.alice.tenant_id)
                assert (old := await repo.get(accounts.alice.id)) is not None
                assert old.home_layout is None
                with pytest.raises(NotFoundError):
                    await repo.set_home_layout(accounts.carol.id, "start_task")
                await repo.set_home_layout(accounts.alice.id, "team_workspace")

            async def set_first_layout() -> None:
                async with factory.begin() as session:
                    repo = UserPreferenceRepository(session, accounts.bob.tenant_id)
                    await repo.set_home_layout(accounts.bob.id, "start_task")

            async def set_first_model() -> None:
                async with factory.begin() as session:
                    repo = UserPreferenceRepository(session, accounts.bob.tenant_id)
                    await repo.set_default_model(accounts.bob.id, "first/model")

            await asyncio.gather(set_first_layout(), set_first_model())
            async with factory() as session:
                repo = UserPreferenceRepository(session, accounts.alice.tenant_id)
                assert (alice := await repo.get(accounts.alice.id)) is not None
                assert (bob := await repo.get(accounts.bob.id)) is not None
                assert alice.home_layout == "team_workspace"
                assert bob.home_layout == "start_task" and bob.default_model == "first/model"
                assert await repo.get(accounts.carol.id) is None
                assert alice.default_model == "legacy/model"
                assert alice.custom_instructions == "Keep these instructions."
                before_rollback = (await session.execute(snapshot, params)).one()

            await asyncio.to_thread(command.downgrade, cfg, _PARENT)
            async with engine.connect() as connection:
                assert (await connection.execute(snapshot, params)).one() == before_rollback
                columns = await connection.run_sync(
                    lambda conn: inspect(conn).get_columns("user_preferences")
                )
                assert "home_layout" not in {column["name"] for column in columns}
                assert (
                    await connection.scalar(text("SELECT version_num FROM alembic_version"))
                    == _PARENT
                )
    finally:
        get_settings.cache_clear()
        await engine.dispose()
        try:
            async with admin.connect() as connection:
                await connection.execute(text(f'DROP DATABASE IF EXISTS "{database}"'))
                assert (
                    await connection.scalar(
                        text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": database}
                    )
                    is None
                )
        finally:
            await admin.dispose()
