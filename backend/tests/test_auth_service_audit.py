"""Auth audit events go through the one audit sink (INV-6, #720).

``AuthService`` used to call ``AuditEventRepository.record`` directly for
``auth.login`` / ``auth.login_failed`` / ``auth.logout``, skipping the
fail-closed envelope validation every other success-path audit write gets from
:class:`~app.services.audit.AuditSink`. These tests pin both halves:

* positive: each auth use-case emits exactly its taxonomy event through
  ``AuditSink.emit`` (spied), with a complete envelope;
* negative (INV-6): a malformed envelope (blank ``request_id`` / ``source_ip``)
  is rejected with :class:`AuditEnvelopeError` and NOTHING is persisted — the
  pre-fix code wrote the malformed row.

Offline: an in-memory SQLite engine with the ORM schema; the service owns no
transaction (the router commits), so each test reads back in the same session.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.auth import InvalidCredentialsError, Principal, hash_password
from app.core.config import Settings
from app.db import models
from app.db.repositories import TenantRepository, UserRepository
from app.domain.audit import AuditAction, AuditEnvelopeError
from app.domain.entities import AuditOutcome, Role, User
from app.services.audit import AuditSink
from app.services.auth_service import AuthService
from tests._db_helpers import copy_sqlite_schema

_EMAIL = "dev@acme.test"
_PASSWORD = "devpassword"


@pytest_asyncio.fixture
async def session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as s:
            yield s
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def user(session: AsyncSession) -> User:
    tenant = await TenantRepository(session).create(name="Acme")
    created = await UserRepository(session, tenant.id).create(
        email=_EMAIL, password_hash=hash_password(_PASSWORD), roles=[Role.MEMBER]
    )
    await session.commit()
    return created


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Spy on ``AuditSink.emit`` — the calls are recorded, then delegated."""
    calls: list[dict[str, Any]] = []
    original = AuditSink.emit

    async def spy(self: AuditSink, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return await original(self, **kwargs)

    monkeypatch.setattr(AuditSink, "emit", spy)
    return calls


def _actions(calls: list[dict[str, Any]]) -> list[str]:
    return [AuditAction(c["action"]).value for c in calls]


def _service(session: AsyncSession) -> AuthService:
    return AuthService(session, Settings())


async def _audit_count(session: AsyncSession) -> int:
    stmt = select(func.count()).select_from(models.AuditEvent)
    return int((await session.execute(stmt)).scalar_one())


async def test_login_emits_auth_login_through_the_sink(
    session: AsyncSession, user: User, emitted: list[dict[str, Any]]
) -> None:
    await _service(session).login(
        email=_EMAIL, password=_PASSWORD, request_id="req-1", source_ip="10.0.0.1"
    )

    assert _actions(emitted) == ["auth.login"]
    call = emitted[0]
    assert call["outcome"] is AuditOutcome.ALLOWED
    assert call["actor"].actor_id == user.id
    assert call["resource_type"] == "session"
    assert call["resource_id"] == str(user.id)
    assert await _audit_count(session) == 1


async def test_wrong_password_emits_auth_login_failed_through_the_sink(
    session: AsyncSession, user: User, emitted: list[dict[str, Any]]
) -> None:
    with pytest.raises(InvalidCredentialsError):
        await _service(session).login(
            email=_EMAIL, password="wrong-password", request_id="req-2", source_ip="10.0.0.1"
        )

    assert _actions(emitted) == ["auth.login_failed"]
    call = emitted[0]
    assert call["outcome"] is AuditOutcome.DENIED
    assert call["actor"].actor_id == user.id
    # The envelope requires a resource id (spec 0004 §2.4); the targeted account.
    assert call["resource_id"] == str(user.id)
    assert call["metadata"] == {"email": _EMAIL}
    assert await _audit_count(session) == 1


async def test_unknown_account_writes_no_audit_event(
    session: AsyncSession, user: User, emitted: list[dict[str, Any]]
) -> None:
    """No tenant to attribute the event to — unchanged behaviour (see #354)."""
    with pytest.raises(InvalidCredentialsError):
        await _service(session).login(
            email="nobody@acme.test", password="x", request_id="req-3", source_ip="10.0.0.1"
        )
    assert emitted == []
    assert await _audit_count(session) == 0


async def test_logout_emits_auth_logout_through_the_sink(
    session: AsyncSession, user: User, emitted: list[dict[str, Any]]
) -> None:
    await _service(session).logout(
        Principal.from_user(user),
        raw_refresh_token=None,
        request_id="req-4",
        source_ip="10.0.0.1",
    )

    assert _actions(emitted) == ["auth.logout"]
    assert emitted[0]["actor"].actor_id == user.id
    assert emitted[0]["resource_id"] == str(user.id)
    assert await _audit_count(session) == 1


# --- INV-6 negatives: a malformed auth envelope is rejected, never persisted --


async def test_login_with_blank_request_id_is_rejected_and_not_persisted(
    session: AsyncSession, user: User
) -> None:
    with pytest.raises(AuditEnvelopeError):
        await _service(session).login(
            email=_EMAIL, password=_PASSWORD, request_id="  ", source_ip="10.0.0.1"
        )
    assert await _audit_count(session) == 0


async def test_failed_login_with_blank_source_ip_is_rejected_and_not_persisted(
    session: AsyncSession, user: User
) -> None:
    with pytest.raises(AuditEnvelopeError):
        await _service(session).login(
            email=_EMAIL, password="wrong-password", request_id="req-5", source_ip=""
        )
    assert await _audit_count(session) == 0


async def test_logout_with_blank_request_id_is_rejected_and_not_persisted(
    session: AsyncSession, user: User
) -> None:
    with pytest.raises(AuditEnvelopeError):
        await _service(session).logout(
            Principal.from_user(user), raw_refresh_token=None, request_id="", source_ip="10.0.0.1"
        )
    assert await _audit_count(session) == 0
