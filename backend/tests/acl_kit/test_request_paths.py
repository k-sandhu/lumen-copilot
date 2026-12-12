from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

import app.db.session as db_session
from app.api.deps import get_object_store_dep
from app.auth import Principal, mint_access_token
from app.core.config import get_settings
from app.db.repositories import SourceRepository
from app.domain.entities import Role, SourceStatus
from app.main import create_app
from app.retrieval import queries

from .subject import AclSubject
from .subjects import SUBJECT_IDS, SUBJECTS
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
