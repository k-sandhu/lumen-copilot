from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import cast

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BooleanClauseList, Grouping

import app.db.session as db_session
from app.api.deps import get_object_store_dep
from app.auth import Principal, mint_access_token
from app.core.config import get_settings
from app.db import models
from app.db.repositories import ChatSessionRepository, MessageRepository, SourceRepository
from app.domain.entities import DocumentStatus, MessageRole, Role, SourceStatus
from app.main import create_app
from app.retrieval import queries
from app.retrieval.permissions import AllowSet
from app.retrieval.service import RetrievalService

from .subject import AclSubject
from .subjects import SUBJECT_IDS, SUBJECTS
from .sync_harness import FakeGateway
from .world import GRANTED_ENFORCED, STALE_BEYOND_WINDOW, STALE_STAMPED, UPLOAD, World

pytestmark = pytest.mark.parametrize("subject", SUBJECTS, ids=SUBJECT_IDS)


async def test_retrieval_paths_agree_on_the_permitted_rows(
    world: World, subject: AclSubject
) -> None:
    user = world.user_id(subject.guest_email)
    allow = world.allow_set(user)
    expected = world.expected_visible(user)
    ids = [doc.document_id for doc in world.docs.values()]
    chunks = [doc.chunk_id for doc in world.docs.values()]

    async with db_session.session_scope() as session:
        listing = await queries.list_documents(session, allow_set=allow, k=len(ids))
        search = await queries.document_search(
            session, allow_set=allow, name_or_query=".txt", k=len(ids)
        )
        names = (
            await session.execute(
                queries.permitted_document_names(allow_set=allow, document_ids=ids)
            )
        ).all()
        permitted_ids = await queries.permitted_document_ids(
            session, allow_set=allow, document_ids=ids
        )
        passages = await queries.load_passages(session, allow_set=allow, chunk_ids=chunks)

    assert {world.key_of(row.document_id) for row in listing} == expected
    assert {world.key_of(row.document_id) for row in search} == expected
    assert {world.key_of(document_id) for document_id, _ in names} == expected
    assert {world.key_of(document_id) for document_id in permitted_ids} == expected
    assert {world.key_of(row.document_id) for row in passages.values()} == expected


async def test_exact_handles_and_conversation_sources_obey_the_same_acl(
    world: World, subject: AclSubject
) -> None:
    user = world.user_id(subject.guest_email)
    allow = world.allow_set(user)
    principal = Principal(user, world.tenant_id, (Role.MEMBER,))
    allowed = world.docs[UPLOAD]
    hidden = world.docs[GRANTED_ENFORCED]

    async with db_session.session_scope() as session:
        retrieval = RetrievalService(session, gateway=FakeGateway())  # type: ignore[arg-type]
        for doc, accessible in [(allowed, True), (hidden, False)]:
            name = f"{doc.key}.txt"
            expected_id = doc.document_id if accessible else None
            rows = await queries.documents_by_exact_name(session, allow_set=allow, name=name, k=5)
            assert [row.document_id for row in rows] == ([expected_id] if accessible else [])
            by_chunk = await queries.document_id_for_permitted_chunk(
                session, allow_set=allow, chunk_id=doc.chunk_id
            )
            assert by_chunk == expected_id
            text = await retrieval.get_document(principal=principal, document_id=doc.document_id)
            assert (text.document_id if text is not None else None) == expected_id
            for handle in (name, str(doc.chunk_id), str(doc.document_id)):
                resolved = await retrieval.resolve_document_text(principal=principal, handle=handle)
                assert not resolved.candidates
                actual = resolved.document.document_id if resolved.document is not None else None
                assert actual == expected_id

        chat = await ChatSessionRepository(session, world.tenant_id).create(
            owner_id=user, model="fixture"
        )
        await MessageRepository(session, world.tenant_id).add_with_id(
            message_id=uuid.uuid4(),
            session_id=chat.id,
            role=MessageRole.ASSISTANT,
            content="Fixture response",
            source_document_ids=[allowed.document_id, hidden.document_id],
        )
        for mentions in ((), ((hidden.document_id, "restricted mention"),)):
            snapshot = await session.execute(
                queries.permitted_conversation_documents(
                    allow_set=allow,
                    session_id=chat.id,
                    mentioned_documents=mentions,
                    dialect=session.get_bind().dialect.name,
                )
            )
            assert dict(snapshot.all()) == {allowed.document_id: f"{UPLOAD}.txt"}


async def test_hybrid_search_drops_an_engine_hit_for_a_stale_mirror(
    world: World, subject: AclSubject
) -> None:
    user = world.user_id(subject.guest_email)
    principal = Principal(user, world.tenant_id, (Role.MEMBER,))
    stale_doc = world.docs[STALE_STAMPED]
    # Simulate OpenSearch still holding an earlier fresh ACL after the SQL row
    # was stale-stamped. Confirm the stale-index hit reaches the real adapter.
    [indexed] = [
        doc
        for doc in world.engine.docs.values()
        if doc["document_id"] == str(stale_doc.document_id)
    ]
    indexed["acl_synced_at"] = datetime.now(UTC).isoformat()
    assert STALE_STAMPED in await world.engine_visible(user)

    store = world.store()
    try:
        async with db_session.session_scope() as session:
            retrieval = RetrievalService(
                session,
                gateway=FakeGateway(),
                store=store,  # type: ignore[arg-type]
            )
            passages = await retrieval.search(principal=principal, query="sample", k=50)
    finally:
        await store.aclose()
    assert {world.key_of(passage.document_id) for passage in passages} == world.expected_visible(
        user
    )


class StatementCaptured(Exception):
    """Stop before evaluating operators specific to PostgreSQL."""


class CaptureStatement:
    def __init__(self) -> None:
        self.statement: Select[tuple[uuid.UUID]] | None = None

    async def execute(self, statement: Select[tuple[uuid.UUID]]) -> None:
        self.statement = statement
        raise StatementCaptured


@pytest.mark.parametrize("path", ["semantic", "lexical"])
async def test_postgres_search_requires_the_shared_permission_predicate(
    subject: AclSubject, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The query operators require PostgreSQL. Inspect the statement shipped to
    # the database and match the full permission predicate as an AND conjunct.
    # The suite separately tests what that predicate does on seeded rows.
    monkeypatch.setattr(queries, "acl_freshness_floor", lambda: datetime(2026, 12, 1, tzinfo=UTC))
    allow = AllowSet.for_user(tenant_id=uuid.uuid4(), user_id=subject.attested_user_id)
    recorder = CaptureStatement()
    session = cast(AsyncSession, recorder)
    with pytest.raises(StatementCaptured):
        if path == "semantic":
            await queries.semantic_search(session, allow_set=allow, query_embedding=[0.1], k=2)
        else:
            await queries.lexical_search(session, allow_set=allow, query="sample", k=2)
    assert recorder.statement is not None
    where = recorder.statement.whereclause
    assert isinstance(where, BooleanClauseList) and where.operator is operators.and_
    clauses = [
        clause.element if isinstance(clause, Grouping) else clause for clause in where.clauses
    ]
    for condition in (
        queries._document_permitted(allow),
        models.Chunk.tenant_id == allow.tenant_id,
        models.Document.status == DocumentStatus.READY.value,
    ):
        assert any(clause.compare(condition) for clause in clauses), f"{path} lost {condition}"


async def test_direct_document_reads_and_foreign_source_are_non_disclosing(
    world: World, subject: AclSubject, no_broker: None
) -> None:
    settings = get_settings()
    app = create_app(settings)
    # Metadata and extracted text need no object storage. A source sync lookup
    # for a foreign ID must fail before dispatching; no_broker keeps the test offline.
    app.dependency_overrides[get_object_store_dep] = lambda: object()

    async with db_session.session_scope() as session:
        source = await SourceRepository(session, world.tenant_id).create(
            owner_id=world.owner_id,
            type="gdrive",
            config={"collection_id": str(world.collection_id), "mode": "my_drive"},
            status=SourceStatus.READY,
        )
        await session.commit()

    owner = Principal(world.owner_id, world.tenant_id, (Role.ADMIN,))
    member = Principal(world.user_id(subject.guest_email), world.tenant_id, (Role.MEMBER,))
    foreign = Principal(world.foreign_user_id, world.foreign_tenant_id, (Role.MEMBER,))

    def bearer(principal: Principal) -> dict[str, str]:
        return {"Authorization": f"Bearer {mint_access_token(principal, settings).token}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        upload = f"/api/v1/documents/{world.docs[UPLOAD].document_id}"
        for principal in (owner, member):
            assert (await client.get(upload, headers=bearer(principal))).status_code == 200
        assert (await client.get(upload)).status_code == 401
        for principal, denied in (
            (owner, ("case:empty_acl", STALE_BEYOND_WINDOW, STALE_STAMPED)),
            (member, (GRANTED_ENFORCED, "case:direct_user")),
            (foreign, (UPLOAD, "case:public")),
        ):
            missing = await client.get(
                f"/api/v1/documents/{uuid.uuid4()}", headers=bearer(principal)
            )
            assert missing.status_code == 404
            for key in denied:
                document = f"/api/v1/documents/{world.docs[key].document_id}"
                for path in (document, f"{document}/text"):
                    response = await client.get(path, headers=bearer(principal))
                    assert response.status_code == 404
                    assert f"{key}.txt" not in response.text

        for source_id in (source.id, uuid.uuid4()):
            response = await client.post(
                f"/api/v1/sources/{source_id}/sync", headers=bearer(foreign)
            )
            assert response.status_code == 404
