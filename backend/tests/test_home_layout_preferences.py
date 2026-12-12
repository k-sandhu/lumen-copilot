"""Account preference persistence for the three Home layouts (#995)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
from alembic import command
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.errors import NotFoundError, ValidationError
from app.db.models import UserPreference
from app.db.repositories import TenantRepository, UserPreferenceRepository, UserRepository
from app.domain.entities import Role, User
from tests._db_helpers import copy_sqlite_schema
from tests.test_db_migration import _alembic_config


@dataclass
class Accounts:
    session: AsyncSession
    alice: User
    bob: User
    carol: User


async def _seed(session: AsyncSession) -> Accounts:
    first = (await TenantRepository(session).create(name="Home layout A")).id
    second = (await TenantRepository(session).create(name="Home layout B")).id
    users = [
        await UserRepository(session, tenant_id).create(
            email=f"{name}@layout.test", password_hash="fixture", roles=[Role.MEMBER]
        )
        for tenant_id, name in ((first, "alice"), (first, "bob"), (second, "carol"))
    ]
    return Accounts(session, *users)


@pytest.fixture
async def accounts() -> AsyncIterator[Accounts]:
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield await _seed(session)
    finally:
        await engine.dispose()


def test_offline_home_layout_migration_adds_nullable_check_and_downgrades(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = _alembic_config("postgresql+asyncpg://u:p@localhost/db")
    command.upgrade(cfg, "0057_message_history_index:0058_home_layout", sql=True)
    up = capsys.readouterr().out.lower()
    assert "alter table user_preferences add column home_layout" in up
    assert "constraint ck_user_preferences_home_layout" in up
    assert all(layout in up for layout in ("ask_resume", "start_task", "team_workspace"))
    assert "alter table user_preferences add column home_layout varchar(20);" in up
    command.downgrade(cfg, "0058_home_layout:0057_message_history_index", sql=True)
    down = capsys.readouterr().out.lower()
    assert "drop constraint ck_user_preferences_home_layout" in down
    assert "alter table user_preferences drop column home_layout" in down
    assert "drop table user_preferences" not in down


async def test_read_preserves_legacy_preferences_and_timestamps(accounts: Accounts) -> None:
    repo = UserPreferenceRepository(accounts.session, accounts.alice.tenant_id)
    account = accounts.alice.id
    assert await repo.get(account) is None
    count = select(func.count()).select_from(UserPreference)
    assert await accounts.session.scalar(count) == 0
    prior = await repo.update(
        account, default_model="fixture/model", custom_instructions="Prefer concise responses."
    )
    assert prior.home_layout is None
    assert await repo.get(account) == prior
    assert not accounts.session.dirty


@pytest.mark.parametrize("layout", ["ask_resume", "start_task", "team_workspace"])
async def test_layout_round_trips_and_survives_independent_updates(
    accounts: Accounts, layout: str
) -> None:
    repo = UserPreferenceRepository(accounts.session, accounts.alice.tenant_id)
    account = accounts.alice.id
    before = await repo.update(
        account, default_model="fixture/model", custom_instructions="Keep my instructions."
    )
    selected = await repo.set_home_layout(account, layout)
    assert selected.home_layout == layout
    assert (selected.default_model, selected.custom_instructions) == (
        before.default_model,
        before.custom_instructions,
    )
    assert selected.created_at == before.created_at

    await repo.set_default_model(account, "fixture/new-model")
    await repo.set_custom_instructions(account, "New instructions.")
    assert (stored := await repo.get(account)) is not None
    assert stored.home_layout == layout
    assert await repo.set_home_layout(account, layout) == stored
    cleared = await repo.set_home_layout(account, None)
    assert cleared.home_layout is None
    assert cleared.default_model == "fixture/new-model"
    assert cleared.custom_instructions == "New instructions."
    assert await repo.get(account) == cleared


async def test_layout_is_isolated_by_user_and_tenant(accounts: Accounts) -> None:
    repo = UserPreferenceRepository(accounts.session, accounts.alice.tenant_id)
    foreign_repo = UserPreferenceRepository(accounts.session, accounts.carol.tenant_id)
    await repo.set_home_layout(accounts.alice.id, "team_workspace")
    await foreign_repo.set_home_layout(accounts.carol.id, "start_task")
    assert await repo.get(accounts.bob.id) is None
    assert await repo.get(accounts.carol.id) is None
    assert await foreign_repo.get(accounts.alice.id) is None
    with pytest.raises(NotFoundError):
        await repo.set_home_layout(accounts.carol.id, "ask_resume")
    assert await repo.get(accounts.carol.id) is None
    assert (foreign := await foreign_repo.get(accounts.carol.id)) is not None
    assert foreign.home_layout == "start_task"
    await repo.set_home_layout(accounts.bob.id, "ask_resume")
    assert (alice := await repo.get(accounts.alice.id)) is not None
    assert alice.home_layout == "team_workspace"


async def test_invalid_layout_rejected_in_repository_and_database(accounts: Accounts) -> None:
    repo = UserPreferenceRepository(accounts.session, accounts.alice.tenant_id)
    account = accounts.alice.id
    with pytest.raises(ValidationError):
        await repo.set_home_layout(account, "start task")
    assert await repo.get(account) is None
    stored = await repo.set_home_layout(account, "ask_resume")
    with pytest.raises(IntegrityError):
        async with accounts.session.begin_nested():
            await accounts.session.execute(
                update(UserPreference).where(UserPreference.id == stored.id).values(home_layout="")
            )
    assert await repo.get(account) == stored
