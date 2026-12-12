"""#953 — exercise the real REST, SQL permission, evidence and audit boundaries."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from jsonschema import Draft202012Validator
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.deps import get_db_session, get_llm_gateway_dep
from app.auth.principal import Principal
from app.auth.tokens import mint_access_token
from app.core.config import get_settings
from app.core.errors import DependencyError, ValidationError
from app.db.repositories import (
    AuditEventRepository,
    ChunkInput,
    ChunkRepository,
    CollectionRepository,
    DocumentRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.entities import DocumentStatus, Role
from app.domain.llm import Completion, Embedding, TokenUsage
from app.main import create_app
from app.retrieval import RetrievalService
from app.search import SearchHit
from tests._db_helpers import copy_sqlite_schema

URL = "/api/v1/answers/structured"
SCHEMA = {
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
}
BODY = {"prompt": "Extract city", "output_schema": SCHEMA}
VALID = {"data": {"city": "Toronto"}, "citations": {"/city": [1]}}


def completion(payload=VALID, **kwargs):
    return Completion(
        content=payload if isinstance(payload, str) else json.dumps(payload),
        model="fixture",
        usage=TokenUsage(prompt_tokens=15, completion_tokens=9),
        **kwargs,
    )


@pytest.fixture(scope="module")
def application():
    return create_app()


@pytest.fixture
async def api(monkeypatch, application):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(copy_sqlite_schema)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    hits = []
    spaces = []
    async with sessions.begin() as db:
        tenant = (await TenantRepository(db).create(name="Local")).id
        foreign = (await TenantRepository(db).create(name="Foreign")).id
        alice = await UserRepository(db, tenant).create(
            email="alice@example.test", password_hash="unused", roles=[Role.MEMBER]
        )
        for scope, owner, text in [
            (tenant, alice.id, "City Toronto, team size 12. Active true."),
            (tenant, alice.id, "City Toronto, team size 14."),
            (tenant, uuid4(), "Restricted Bob"),
            (foreign, uuid4(), "Restricted Carol"),
        ]:
            space = await CollectionRepository(db, scope).create(owner_id=owner, name="Space")
            spaces.append(space.id)
            doc = await DocumentRepository(db, scope).create(
                owner_id=owner,
                collection_id=space.id,
                filename="team.txt",
                mime_type="text/plain",
                size_bytes=len(text),
                storage_key=str(uuid4()),
                acl_enforced=False,
                status=DocumentStatus.READY,
            )
            (chunk,) = await ChunkRepository(db, scope).replace_for_document(
                doc.id,
                [
                    ChunkInput(
                        text=text, char_start=0, char_end=len(text), embedding_fingerprint="a" * 64
                    )
                ],
            )
            hits.append(SearchHit(chunk.id, doc.id, 1.0, 0, "a" * 64))

    # Even a stale index returning every owner's and tenant's chunks cannot
    # authorize them. Only the external index and provider are faked.
    store = AsyncMock()
    store.hybrid_search.return_value = hits
    monkeypatch.setattr(RetrievalService, "_search_store", lambda self: store)
    gateway = AsyncMock(enabled=True)
    gateway.embed.return_value = [Embedding(vector=[0.0], model="test")]
    gateway.chat.return_value = completion()

    async def session():
        async with sessions() as db:
            yield db

    async def events():
        async with sessions() as db:
            rows = await AuditEventRepository(db, tenant).list_recent()
            assert len(rows) == 2
            assert all(row.actor_id == alice.id for row in rows)
            assert rows[0].request_id == rows[1].request_id
            return {row.action: row for row in rows}

    monkeypatch.setitem(application.dependency_overrides, get_db_session, session)
    monkeypatch.setitem(application.dependency_overrides, get_llm_gateway_dep, lambda: gateway)
    principal = Principal(alice.id, tenant, (Role.MEMBER,))
    token = mint_access_token(principal, get_settings()).token
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        client.headers["Authorization"] = f"Bearer {token}"
        yield client, gateway, hits, spaces, events
    await engine.dispose()


async def test_cited_answer_contract_and_audit(api):
    client, gateway, hits, _, events = api
    response = await client.post(URL, json=BODY)
    assert response.status_code == 200, response.text
    result = response.json()
    contract = yaml.safe_load(
        (Path(__file__).parents[2] / "contracts/openapi.yaml").read_text(encoding="utf-8")
    )
    spec = contract["components"]["schemas"]["StructuredAnswer"]
    Draft202012Validator({"components": contract["components"], **spec}).validate(result)
    assert result["grounded"] and result["schema_valid"] and result["refusal_reason"] is None
    assert result["data"] == VALID["data"]
    assert result["citations"] == [
        {
            "path": "/city",
            "chunk_id": str(hits[0].chunk_id),
            "document_id": str(hits[0].document_id),
            "char_start": 0,
            "char_end": len("City Toronto, team size 12. Active true."),
        }
    ]
    sent = str(gateway.chat.await_args)
    assert "Toronto" in sent and "Restricted" not in sent
    rows = await events()
    assert rows["retrieval.query"].metadata["hit_count"] == 2
    answer = rows["answer.generated"]
    assert answer.outcome.value == "allowed"
    assert answer.metadata["model"] == "fixture"
    assert answer.metadata["route"] == URL
    assert len(answer.metadata["schema_revision"]) == 64
    assert answer.metadata["prompt_tokens"] == 15
    assert answer.metadata["citation_count"] == 1
    for secret in (
        "Extract city",
        "Toronto",
        "Restricted",
        str(hits[2].document_id),
        str(hits[3].document_id),
    ):
        assert secret not in str(rows)


async def test_nested_conflict_unknown_and_pointer_escaping(api):
    client, gateway, *_ = api
    schema = {
        "type": "object",
        "properties": {
            "a/b~": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "city": {"type": "string"},
                        "size": {"type": ["integer", "null"]},
                    },
                    "required": ["city", "size"],
                },
            }
        },
    }
    # Both sources name the same city but disagree about size.
    data = {"a/b~": [{"city": "Toronto", "size": None}]}
    gateway.chat.return_value = completion({"data": data, "citations": {"/a~1b~0/0/city": [1, 2]}})
    result = (
        await client.post(URL, json={**BODY, "output_schema": schema, "min_citations_per_field": 2})
    ).json()
    assert result["data"] == data
    assert [item["path"] for item in result["citations"]] == ["/a~1b~0/0/city"] * 2


@pytest.mark.parametrize(
    "citations",
    [{}, {"/other": [1]}, {"/city": [3]}, {"/city": [True]}, {"/city": [1, 1]}, {"/city": [0]}],
)
async def test_missing_unknown_or_invalid_citations_refuse(api, citations):
    client, gateway, *_, events = api
    gateway.chat.return_value = completion({**VALID, "citations": citations})
    response = await client.post(URL, json=BODY)
    assert response.status_code == 200
    result = response.json()
    assert result["refusal_reason"] == "insufficient_citations"
    assert result["data"] is None and result["citations"] == []
    assert not result["grounded"] and not result["schema_valid"]
    assert gateway.chat.await_count == 2
    assert (await events())["answer.generated"].outcome.value == "denied"


async def test_one_uncited_nested_claim_blocks_whole_record(api):
    client, gateway, *_ = api
    schema = {
        **SCHEMA,
        "properties": {
            **SCHEMA["properties"],
            "counts": {"type": "array", "items": {"type": "integer"}},
        },
    }
    gateway.chat.return_value = completion(
        {
            "data": {"city": "Toronto", "counts": [12, 14]},
            "citations": {"/city": [1], "/counts/0": [1]},
        }
    )
    assert (await client.post(URL, json={**BODY, "output_schema": schema})).json()["data"] is None


@pytest.mark.parametrize("value", ["Restricted Bob", "Paris", ""])
async def test_permitted_id_is_insufficient_for_unsupported_value(api, value):
    client, gateway, *_ = api
    gateway.chat.return_value = completion({**VALID, "data": {"city": value}})
    result = await client.post(URL, json=BODY)
    assert result.json()["data"] is None
    assert "Restricted" not in result.text


async def test_conflicting_passage_cannot_be_counted_as_support(api):
    client, gateway, *_ = api
    schema = {"type": "object", "properties": {"size": {"type": "integer"}}}
    gateway.chat.return_value = completion({"data": {"size": 12}, "citations": {"/size": [1, 2]}})
    response = await client.post(
        URL, json={**BODY, "output_schema": schema, "min_citations_per_field": 2}
    )
    assert response.json()["refusal_reason"] == "insufficient_citations"


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"type": "array"},
        {**SCHEMA, "required": ["missing"]},
        {**SCHEMA, "$ref": "https://example.test/private"},
        {"type": "object", "properties": {"x": {"$ref": "file:///private"}}},
        {"type": "object", "properties": {"x": {"type": "bad"}}},
        {"type": "object", "properties": {"x": {"type": "string", "pattern": "x"}}},
        {"type": "object", "properties": {"x": {"type": "string", "minLength": -1}}},
        {"type": "object", "properties": {"x": {"type": "string", "enum": []}}},
        {"type": "object", "properties": {str(i): {"type": "integer"} for i in range(64)}},
        {**SCHEMA, "description": "é" * 4200},
        {
            "type": "object",
            "properties": {
                "x": json.loads('{"type":"array","items":' * 6 + '{"type":"string"}' + "}" * 6)
            },
        },
    ],
)
async def test_bad_schema_before_retrieval(api, bad):
    client, gateway, *_ = api
    response = await client.post(URL, json={**BODY, "output_schema": bad})
    assert response.status_code == 422
    assert "private" not in response.text
    gateway.embed.assert_not_awaited()
    gateway.chat.assert_not_awaited()


@pytest.mark.parametrize(
    "patch",
    [
        {"prompt": " "},
        {"prompt": "a" * 4001},
        {"collection_ids": []},
        {"source_ids": ["bad"]},
        {"min_citations_per_field": 0},
        {"min_citations_per_field": True},
        {"tenant_id": str(uuid4())},
    ],
)
async def test_invalid_input(api, patch):
    client, gateway, *_ = api
    assert (await client.post(URL, json={**BODY, **patch})).status_code == 422
    gateway.embed.assert_not_awaited()


async def test_unauthenticated(api):
    client, gateway, *_ = api
    client.headers.clear()
    assert (await client.post(URL, json=BODY)).status_code == 401
    gateway.embed.assert_not_awaited()


@pytest.mark.parametrize("key", ["collection_ids", "source_ids"])
async def test_scope_miss_never_widens(api, key):
    client, gateway, _, spaces, events = api
    ids = spaces[2:] if key == "collection_ids" else [uuid4()]
    response = await client.post(URL, json={**BODY, key: list(map(str, ids))})
    assert response.json()["refusal_reason"] == "no_evidence"
    gateway.chat.assert_not_awaited()
    assert (await events())["retrieval.query"].metadata["hit_count"] == 0


async def test_scoped_repair_is_bounded_and_audited(api):
    client, gateway, hits, spaces, events = api
    gateway.chat.side_effect = [completion("PRIVATE broken"), completion()]
    response = await client.post(URL, json={**BODY, "collection_ids": [str(spaces[1])]})
    assert response.json()["citations"][0]["chunk_id"] == str(hits[1].chunk_id)
    assert "PRIVATE" not in str(gateway.chat.await_args) + response.text
    meta = (await events())["answer.generated"].metadata
    assert meta["attempts"] == 2 and meta["completion_tokens"] == 18


@pytest.mark.parametrize(
    "bad",
    [
        completion("PRIVATE broken"),
        completion({"data": {"city": 123}, "citations": {"/city": [1]}}),
        completion({**VALID, "data": {"city": "Toronto", "extra": "PRIVATE"}}),
        completion('{"data":{"city":"PRIVATE","city":"Toronto"},"citations":{"/city":[1]}}'),
        completion(content_filtered=True),
        completion(finish_reason="length"),
    ],
)
async def test_invalid_output_never_escapes(api, bad):
    client, gateway, *_, events = api
    gateway.chat.return_value = bad
    response = await client.post(URL, json=BODY)
    assert response.json()["refusal_reason"] == "invalid_output"
    assert gateway.chat.await_count == 2
    assert "PRIVATE" not in response.text + str(await events())


@pytest.mark.parametrize("error", [DependencyError, ValidationError])
async def test_provider_failure_is_safe_and_durable(api, error):
    client, gateway, *_, events = api
    gateway.chat.side_effect = error("PRIVATE")
    response = await client.post(URL, json=BODY)
    assert response.json()["refusal_reason"] == "unavailable"
    rows = await events()
    assert rows["answer.generated"].outcome.value == "error"
    assert "PRIVATE" not in response.text + str(rows)


async def test_revocation_during_generation_blocks_release(api, monkeypatch):
    client, gateway, *_, events = api

    async def revoke(*args, **kwargs):
        monkeypatch.setattr(RetrievalService, "read_passages", AsyncMock(return_value=[]))
        return completion()

    gateway.chat.side_effect = revoke
    result = (await client.post(URL, json=BODY)).json()
    assert result["refusal_reason"] == "evidence_changed" and result["data"] is None
    assert (await events())["answer.generated"].metadata["citation_count"] == 0


async def test_no_record_if_audit_commit_fails(api, monkeypatch):
    client, gateway, *_ = api
    monkeypatch.setattr(
        AuditEventRepository,
        "record_committed",
        AsyncMock(side_effect=DependencyError("audit unavailable")),
    )
    response = await client.post(URL, json=BODY)
    assert response.status_code == 503
    assert "Toronto" not in response.text
    gateway.chat.assert_not_awaited()


async def test_retrieval_failure_is_audited(api):
    client, gateway, *_, events = api
    gateway.embed.side_effect = DependencyError("PRIVATE")
    response = await client.post(URL, json=BODY)
    assert response.json()["refusal_reason"] == "unavailable"
    assert all(e.outcome.value == "error" for e in (await events()).values())
    gateway.chat.assert_not_awaited()


async def test_typed_extraction_and_constraints(api):
    client, gateway, *_ = api
    schema = {
        "type": "object",
        "properties": {
            "size": {"type": "integer", "minimum": 10, "maximum": 13},
            "active": {"type": "boolean"},
        },
        "required": ["size", "active"],
    }
    data = {"size": 12, "active": True}
    gateway.chat.side_effect = [
        completion(
            {"data": {"size": 14, "active": True}, "citations": {"/size": [2], "/active": [1]}}
        ),
        completion({"data": data, "citations": {"/size": [1], "/active": [1]}}),
    ]
    result = (await client.post(URL, json={**BODY, "output_schema": schema})).json()
    assert result["data"] == data
    assert gateway.chat.await_count == 2
