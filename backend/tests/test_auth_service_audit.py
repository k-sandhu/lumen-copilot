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
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.auth import InvalidCredentialsError, Principal, hash_password
from app.core.config import Settings
from app.db import models
from app.db.audit_transactions import DurableAuditTransactions, UnsafeAuditTransactionTopology
from app.db.repositories import TenantRepository, UserRepository
from app.domain.audit import AuditAction, AuditEnvelopeError
from app.domain.entities import AuditOutcome, Role, User
from app.services.audit import AuditSink
from app.services.auth_service import AuthService
from tests._db_helpers import copy_sqlite_schema

_EMAIL = "dev@acme.test"
_PASSWORD = "devpassword"


@pytest_asyncio.fixture
async def db_engines(
    tmp_path: Path,
) -> AsyncIterator[tuple[AsyncEngine, async_sessionmaker[AsyncSession], DurableAuditTransactions]]:
    """Two independent engines over one WAL SQLite DB — mirrors production topology."""
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'auth_service_audit.db'}"
    caller_engine = create_async_engine(db_url)
    audit_engine = create_async_engine(db_url)
    durable_audit = DurableAuditTransactions(audit_engine, operation_timeout_seconds=5.0)
    try:
        async with caller_engine.begin() as conn:
            await conn.execute(text("PRAGMA journal_mode=WAL"))
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=caller_engine, expire_on_commit=False)
        yield caller_engine, factory, durable_audit
    finally:
        await durable_audit.dispose()
        await caller_engine.dispose()


@pytest_asyncio.fixture
async def session(
    db_engines: tuple[AsyncEngine, async_sessionmaker[AsyncSession], DurableAuditTransactions],
) -> AsyncIterator[AsyncSession]:
    _, factory, _ = db_engines
    async with factory() as s:
        yield s


@pytest.fixture
def durable_audit(
    db_engines: tuple[AsyncEngine, async_sessionmaker[AsyncSession], DurableAuditTransactions],
) -> DurableAuditTransactions:
    return db_engines[2]


@pytest.fixture
def sessionmaker(
    db_engines: tuple[AsyncEngine, async_sessionmaker[AsyncSession], DurableAuditTransactions],
) -> async_sessionmaker[AsyncSession]:
    return db_engines[1]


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


def _service(
    session: AsyncSession,
    durable_audit: DurableAuditTransactions | None = None,
) -> AuthService:
    return AuthService(session, Settings(), durable_audit=durable_audit)


async def _audit_count(session: AsyncSession) -> int:
    stmt = select(func.count()).select_from(models.AuditEvent)
    return int((await session.execute(stmt)).scalar_one())


async def test_login_emits_auth_login_through_the_sink(
    session: AsyncSession,
    durable_audit: DurableAuditTransactions,
    user: User,
    emitted: list[dict[str, Any]],
) -> None:
    await _service(session, durable_audit).login(
        email=_EMAIL, password=_PASSWORD, request_id="req-1", source_ip="10.0.0.1"
    )

    assert _actions(emitted) == ["auth.login"]
    call = emitted[0]
    assert call["outcome"] is AuditOutcome.ALLOWED
    assert call["actor"].actor_id == user.id
    assert call["resource_type"] == "session"
    assert call["resource_id"] == str(user.id)
    assert await _audit_count(session) == 1


async def test_wrong_password_emits_durable_auth_login_failed_surviving_rollback(
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    durable_audit: DurableAuditTransactions,
    user: User,
    emitted: list[dict[str, Any]],
) -> None:
    wrong_secret = "never-log-this-password-!@#"
    with pytest.raises(InvalidCredentialsError):
        await _service(session, durable_audit).login(
            email=_EMAIL, password=wrong_secret, request_id="req-2", source_ip="10.0.0.1"
        )

    # Simulate FastAPI's request session tearing down without commit on 401.
    await session.rollback()

    assert _actions(emitted) == ["auth.login_failed"]
    call = emitted[0]
    assert call["outcome"] is AuditOutcome.DENIED
    assert call["actor"].actor_id == user.id
    # The envelope requires a resource id (spec 0004 §2.4); the targeted account.
    assert call["resource_id"] == str(user.id)
    assert call["metadata"] == {"email": _EMAIL, "reason": "invalid_credentials"}

    # Read back from a fresh session: the row must survive caller rollback (#354).
    async with sessionmaker() as verify_session:
        rows = (await verify_session.execute(select(models.AuditEvent))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.tenant_id == user.tenant_id
    assert row.actor_id == user.id
    assert row.action == "auth.login_failed"
    assert row.resource_type == "session"
    assert row.resource_id == str(user.id)
    assert row.outcome == "denied"
    assert row.request_id == "req-2"
    assert row.source_origin == "client"
    assert row.source_ip == "10.0.0.1"
    assert row.event_metadata == {"email": _EMAIL, "reason": "invalid_credentials"}
    assert wrong_secret not in str(row.event_metadata)
    assert user.password_hash not in str(row.event_metadata)


async def test_failed_login_does_not_commit_callers_pending_write(
    tmp_path: Path,
) -> None:
    """R1-001: durable auth.login_failed must never commit unrelated caller work.

    SQLite permits only one active write transaction per file (unlike Postgres
    MVCC), so using separate caller/audit SQLite files (mirroring
    ``test_audit_commit_reconciliation.py``) lets the caller keep an open write
    transaction while ``DurableAuditTransactions`` commits independently.
    """
    caller_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'caller.db'}")
    audit_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'audit.db'}")
    provider = DurableAuditTransactions(audit_engine, operation_timeout_seconds=5.0)
    try:
        for engine in (caller_engine, audit_engine):
            async with engine.begin() as conn:
                await conn.run_sync(copy_sqlite_schema)
        caller_factory = async_sessionmaker(bind=caller_engine, expire_on_commit=False)
        audit_factory = async_sessionmaker(bind=audit_engine, expire_on_commit=False)

        async with caller_factory() as seed:
            tenant = await TenantRepository(seed).create(name="Acme")
            created_user = await UserRepository(seed, tenant.id).create(
                email=_EMAIL, password_hash=hash_password(_PASSWORD), roles=[Role.MEMBER]
            )
            await seed.commit()

        # Mirror the tenant/user FK targets in the audit DB so SQLite FKs pass.
        async with audit_factory() as audit_seed:
            audit_seed.add(models.Tenant(id=tenant.id, name="Acme"))
            audit_seed.add(
                models.User(
                    id=created_user.id,
                    tenant_id=tenant.id,
                    email=_EMAIL,
                    password_hash=created_user.password_hash,
                    roles=[Role.MEMBER.value],
                )
            )
            await audit_seed.commit()

        async with caller_factory() as caller_session:
            pending = await TenantRepository(caller_session).create(name="must-roll-back")
            await caller_session.flush()

            with pytest.raises(InvalidCredentialsError):
                await _service(caller_session, provider).login(
                    email=_EMAIL,
                    password="wrong-password",
                    request_id="req-iso",
                    source_ip="10.0.0.1",
                )
            await caller_session.rollback()

        async with caller_factory() as verify_caller:
            assert (
                await verify_caller.execute(
                    select(models.Tenant).where(models.Tenant.id == pending.id)
                )
            ).scalar_one_or_none() is None
            assert await _audit_count(verify_caller) == 0

        async with audit_factory() as verify_audit:
            assert await _audit_count(verify_audit) == 1
    finally:
        await provider.dispose()
        await caller_engine.dispose()


async def test_auth_service_rejects_caller_engine_for_durable_audit(
    db_engines: tuple[AsyncEngine, async_sessionmaker[AsyncSession], DurableAuditTransactions],
    session: AsyncSession,
) -> None:
    """R1-001: passing the caller's own engine fails closed at construction."""
    caller_engine = db_engines[0]
    same_engine_provider = DurableAuditTransactions(caller_engine, operation_timeout_seconds=1.0)
    with pytest.raises(UnsafeAuditTransactionTopology):
        AuthService(session, Settings(), durable_audit=same_engine_provider)


async def test_login_without_durable_audit_fails_closed(
    session: AsyncSession,
    user: User,
) -> None:
    """Login must never silently fall back to the request session for failure audits."""
    with pytest.raises(RuntimeError, match="DurableAuditTransactions"):
        await _service(session, None).login(
            email=_EMAIL, password=_PASSWORD, request_id="req-no-durable", source_ip="10.0.0.1"
        )


@pytest.mark.parametrize(
    ("raw_ip", "expected_origin", "expected_ip"),
    [
        ("[::ffff:192.0.2.1]:443", "client", "::ffff:c000:201"),
        ("203.0.113.7/32", "client", "203.0.113.7"),
        ("unknown", "unknown", None),
    ],
    ids=["mapped-ipv6-bracket-port", "ipv4-slash32", "unknown-sentinel"],
)
async def test_failed_login_normalizes_source_origin_and_ip(
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    durable_audit: DurableAuditTransactions,
    user: User,
    raw_ip: str,
    expected_origin: str,
    expected_ip: str | None,
) -> None:
    """spec 0004 §2.4: source_origin and source_ip agree and satisfy CHECK constraint."""
    with pytest.raises(InvalidCredentialsError):
        await _service(session, durable_audit).login(
            email=_EMAIL, password="wrong-password", request_id="req-norm", source_ip=raw_ip
        )
    await session.rollback()

    async with sessionmaker() as verify_session:
        row = (await verify_session.execute(select(models.AuditEvent))).scalar_one()
    assert row.source_origin == expected_origin
    assert row.source_ip == expected_ip


async def test_unknown_account_writes_no_audit_event(
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    durable_audit: DurableAuditTransactions,
    user: User,
    emitted: list[dict[str, Any]],
) -> None:
    """No tenant to attribute the event to — never fabricate a cross-tenant row."""
    with pytest.raises(InvalidCredentialsError):
        await _service(session, durable_audit).login(
            email="nobody@acme.test", password="x", request_id="req-3", source_ip="10.0.0.1"
        )
    await session.rollback()
    assert emitted == []
    async with sessionmaker() as verify_session:
        assert await _audit_count(verify_session) == 0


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
    session: AsyncSession,
    durable_audit: DurableAuditTransactions,
    user: User,
) -> None:
    with pytest.raises(AuditEnvelopeError):
        await _service(session, durable_audit).login(
            email=_EMAIL, password=_PASSWORD, request_id="  ", source_ip="10.0.0.1"
        )
    assert await _audit_count(session) == 0


async def test_failed_login_with_blank_source_ip_is_rejected_and_not_persisted(
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    durable_audit: DurableAuditTransactions,
    user: User,
) -> None:
    with pytest.raises(AuditEnvelopeError):
        await _service(session, durable_audit).login(
            email=_EMAIL, password="wrong-password", request_id="req-5", source_ip=""
        )
    async with sessionmaker() as verify_session:
        assert await _audit_count(verify_session) == 0


async def test_logout_with_blank_request_id_is_rejected_and_not_persisted(
    session: AsyncSession, user: User
) -> None:
    with pytest.raises(AuditEnvelopeError):
        await _service(session).logout(
            Principal.from_user(user), raw_refresh_token=None, request_id="", source_ip="10.0.0.1"
        )
    assert await _audit_count(session) == 0
