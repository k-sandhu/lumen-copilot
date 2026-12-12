"""Authenticated Home feed pages through the production router and permission SQL."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse
from uuid import UUID

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db_session
from app.auth.principal import Principal
from app.auth.tokens import mint_access_token
from app.core.config import get_settings
from app.db import models
from app.db.repositories import (
    CollectionRepository,
    DocumentRepository,
    GroupRepository,
    SourceRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.audit import AuditAction
from app.domain.entities import DocumentStatus, Role, User
from app.main import create_app
from app.search.filters import acl_freshness_floor
from app.services.audit import AuditSink
from tests._db_helpers import copy_sqlite_schema

_FEED = "/api/v1/home/documents"


@dataclass
class HomeWorld:
    sessionmaker: async_sessionmaker[AsyncSession]
    client: AsyncClient
    reader: Principal
    owner: Principal
    outsider: Principal
    group: UUID
    docs: dict[str, UUID]

    async def feed(
        self,
        feed: str,
        *,
        principal: Principal | None = None,
        **params: str | int,
    ) -> Response:
        return await self.client.get(
            _FEED, params={"feed": feed, **params}, headers=_auth(principal or self.reader)
        )


def _auth(principal: Principal) -> dict[str, str]:
    token = mint_access_token(principal, get_settings()).token
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgresql", marks=pytest.mark.live)])
async def sessionmaker(
    request: pytest.FixtureRequest,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    if request.param == "sqlite":
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    else:
        url = os.environ.get("HOME_FEED_TEST_DATABASE_URL")
        if not url:
            pytest.skip("An isolated, migrated Home feed fixture database is required.")
        parsed = urlparse(url)
        assert (
            parsed.scheme == "postgresql+asyncpg"
            and parsed.hostname == "127.0.0.1"
            and parsed.port is not None
            and 47100 <= parsed.port < 47180
            and parsed.path == "/lumentest_home_feed"
        ), "Expected a disposable loopback Home feed database."
        engine = create_async_engine(url)
    try:
        if request.param == "sqlite":
            async with engine.begin() as conn:
                await conn.run_sync(copy_sqlite_schema)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def world(sessionmaker: async_sessionmaker[AsyncSession]) -> AsyncIterator[HomeWorld]:
    now = datetime.now(UTC)
    docs: dict[str, UUID] = {}
    async with sessionmaker() as session:
        tenant = await TenantRepository(session).create(name="Home test tenant")
        foreign = await TenantRepository(session).create(name="Foreign test tenant")
        users = UserRepository(session, tenant.id)
        owner = await users.create(email="owner@home.test", password_hash="h", roles=[Role.ADMIN])
        reader = await users.create(
            email="reader@home.test", password_hash="h", roles=[Role.MEMBER]
        )
        outsider = await UserRepository(session, foreign.id).create(
            email="foreign@home.test", password_hash="h", roles=[Role.MEMBER]
        )
        # The reader has no grant on this parent.
        collection = await CollectionRepository(session, tenant.id).create(
            owner_id=owner.id, name="private parent"
        )
        foreign_collection = await CollectionRepository(session, foreign.id).create(
            owner_id=outsider.id, name="foreign parent"
        )
        source = await SourceRepository(session, tenant.id).create(
            owner_id=owner.id, type="web", config={}
        )
        groups = GroupRepository(session, tenant.id)
        group = await groups.create(name="Reader group", created_by=owner.id)
        await groups.add_member(group_id=group.id, user_id=reader.id, added_by=owner.id)

        async def make(
            name: str,
            *,
            actor: User = owner,
            status: DocumentStatus = DocumentStatus.READY,
            age: int = 0,
            connected: bool = False,
            mirror: list[str] | None = None,
            synced: datetime | None = None,
        ) -> None:
            doc = await DocumentRepository(session, actor.tenant_id).create(
                owner_id=actor.id,
                collection_id=collection.id
                if actor.tenant_id == tenant.id
                else foreign_collection.id,
                filename=f"{name}.txt",
                mime_type="text/plain",
                size_bytes=1,
                storage_key=f"private/{actor.tenant_id}/{name}",
                source_id=source.id if connected else None,
                status=status,
                acl_enforced=mirror is not None,
                acl_principals=mirror,
                acl_synced_at=synced,
            )
            row = await session.get(models.Document, doc.id)
            assert row is not None
            row.created_at = now - timedelta(seconds=age)
            docs[name] = doc.id

        await make("upload_a", actor=reader, age=2)
        await make("upload_b", actor=reader, age=2)
        await make("direct", age=3)
        await make("group", age=2)
        await make("mirror", connected=True, mirror=[f"user:{reader.id}"], synced=now)
        await make(
            "stale",
            connected=True,
            mirror=[f"user:{reader.id}"],
            synced=acl_freshness_floor() - timedelta(hours=1),
        )
        await make("empty_mirror", connected=True, mirror=[], synced=now)
        await make("pending", actor=reader, status=DocumentStatus.PENDING)
        await make("hidden")
        await make("own_connector", connected=True)
        await make("foreign", actor=outsider)

        for name, principal_id, principal_type in (
            ("direct", reader.id, "user"),
            ("group", group.id, "group"),
            ("empty_mirror", reader.id, "user"),
        ):
            session.add(
                models.Grant(
                    tenant_id=tenant.id,
                    resource_type="document",
                    resource_id=docs[name],
                    principal_type=principal_type,
                    principal_id=principal_id,
                    role="viewer",
                    granted_by=owner.id,
                )
            )
        await session.commit()

    app = create_app()

    async def session_for_request() -> AsyncIterator[AsyncSession]:
        async with sessionmaker() as session:
            if session.get_bind().dialect.name == "postgresql":
                # Other fixture connections remain privileged for seed and readback.
                await session.execute(text("SET LOCAL ROLE lumen_home_feed_fixture"))
            yield session

    app.dependency_overrides[get_db_session] = session_for_request
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        yield HomeWorld(
            sessionmaker=sessionmaker,
            client=client,
            reader=Principal.from_user(reader),
            owner=Principal.from_user(owner),
            outsider=Principal.from_user(outsider),
            group=group.id,
            docs=docs,
        )


def _ids(body: dict) -> list[str]:
    return [item["id"] for item in body["items"]]


async def test_home_feeds_apply_tenant_readiness_and_acl_before_pagination(
    world: HomeWorld,
) -> None:
    additions = await world.feed("additions", limit=3)
    assert additions.status_code == 200, additions.text
    assert additions.headers["cache-control"] == "private, no-store"
    body = additions.json()
    assert set(body) == {"items", "next_cursor"}
    assert all(set(item) == {"id", "filename", "created_at"} for item in body["items"])
    assert _ids(body) == [str(world.docs[key]) for key in ("mirror", "group", "direct")]
    assert body["next_cursor"] is None

    first = await world.feed("uploads", limit=1)
    assert first.status_code == 200, first.text
    assert first.json()["next_cursor"]
    second = await world.feed("uploads", cursor=first.json()["next_cursor"], limit=1)
    assert second.status_code == 200, second.text
    assert _ids(first.json()) + _ids(second.json()) == [
        str(doc) for doc in sorted([world.docs["upload_a"], world.docs["upload_b"]], reverse=True)
    ]
    assert second.json()["next_cursor"] is None
    owner_additions = await world.feed("additions", principal=world.owner)
    assert _ids(owner_additions.json()) == [str(world.docs["own_connector"])]
    assert (await world.feed("additions", principal=world.outsider)).json() == {
        "items": [],
        "next_cursor": None,
    }
    assert _ids((await world.feed("uploads", principal=world.outsider)).json()) == [
        str(world.docs["foreign"])
    ]


async def test_home_feed_cursors_are_bound_and_boundary_removal_preserves_resume(
    world: HomeWorld,
) -> None:
    first = await world.feed("additions", limit=1)
    assert first.status_code == 200, first.text
    cursor = first.json()["next_cursor"]
    assert isinstance(cursor, str)
    tampered = ("A" if cursor[0] != "A" else "B") + cursor[1:]
    bad = await world.feed("additions", cursor=tampered)
    assert bad.status_code == 422
    for invalid in (
        await world.feed("uploads", cursor=cursor),
        await world.feed("additions", cursor=cursor, principal=world.owner),
        await world.feed("additions", cursor=cursor, principal=world.outsider),
    ):
        assert invalid.status_code == 422
        assert invalid.json()["code"] == bad.json()["code"] == "invalid_cursor"
        assert cursor not in invalid.text

    document_url = f"/api/v1/documents/{world.docs['group']}"
    assert (await world.client.get(document_url, headers=_auth(world.reader))).status_code == 200
    async with world.sessionmaker() as session:
        row = await session.get(models.Document, world.docs["mirror"])
        assert row is not None
        await session.delete(row)
        assert await GroupRepository(session, world.reader.tenant_id).remove_member(
            group_id=world.group, user_id=world.reader.user_id
        )
        await session.commit()

    next_page = await world.feed("additions", cursor=cursor)
    assert next_page.status_code == 200, next_page.text
    assert _ids(next_page.json()) == [str(world.docs["direct"])]
    assert next_page.json()["next_cursor"] is None
    assert (await world.client.get(document_url, headers=_auth(world.reader))).status_code == 404


async def test_home_feed_validates_auth_and_records_only_safe_audit_data(world: HomeWorld) -> None:
    missing_auth = await world.client.get(_FEED, params={"feed": "uploads"})
    assert missing_auth.status_code == 401
    expired_settings = get_settings().model_copy(update={"access_token_ttl_seconds": -1})
    expired_token = mint_access_token(world.reader, expired_settings).token
    expired = await world.client.get(
        _FEED, params={"feed": "uploads"}, headers={"Authorization": f"Bearer {expired_token}"}
    )
    assert expired.status_code == 401
    missing_feed = await world.client.get(_FEED, headers=_auth(world.reader))
    assert missing_feed.status_code == 422
    for response in (
        await world.feed("unknown"),
        await world.feed("uploads", limit=21),
        await world.feed("uploads", cursor="x" * 513),
    ):
        assert response.status_code == 422

    valid = await world.feed("uploads", limit=1)
    assert valid.status_code == 200, valid.text
    async with world.sessionmaker() as session:
        [event] = (
            await session.scalars(
                select(models.AuditEvent).where(
                    models.AuditEvent.tenant_id == world.reader.tenant_id,
                    models.AuditEvent.action == AuditAction.RETRIEVAL_QUERY.value,
                )
            )
        ).all()
    assert event.actor_id == world.reader.user_id
    assert event.resource_type == "home_document_feed"
    assert event.event_metadata == {"feed": "uploads", "result_count": 1}
    assert valid.json()["next_cursor"] not in str(event.event_metadata)


async def test_home_feed_fails_closed_when_audit_cannot_write(
    world: HomeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail_audit(*args: object, **kwargs: object) -> None:
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(AuditSink, "emit", fail_audit)
    response = await world.feed("uploads")
    assert response.status_code == 500
    assert "items" not in response.json()
    assert "upload_a.txt" not in response.text
