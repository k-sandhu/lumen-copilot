"""Full-document summaries with explicit evidence coverage (#981, spec 0057).

Drives ``POST /api/v1/documents/{id}/summarize`` end-to-end against an offline
StaticPool SQLite database and a **fake LLM gateway** injected through
``get_llm_gateway_dep``. The real service, router, permission chokepoint, audit
sink and denial guard all run; only the model is faked.

Covered:

* full multi-chunk coverage (every window read, ``complete`` true, the decisive
  last-chunk exception reaches the model and is cited);
* explicit partial coverage — the chunk budget, the window budget, a provider error,
  a truncated output, the request deadline and an extraction gap each yield
  ``complete: false`` with exact ``uncovered_ranges`` / section statuses;
* INV-3 citation validity: every statement cites at least one real, covered chunk
  of this document. Uncited lines and out-of-range markers are dropped;
* INV-1 / INV-2: cross-tenant / other-user / missing → 404 with durable
  ``permission.denied``, before any model call (and before the 503/409 gates);
  permission lost mid-run → 404 with no summary;
* INV-4 unauthenticated → 401; INV-8 not ready / no text → 409, malformed or
  over-ceiling body → 422;
* INV-6: ``document.summarized`` persisted with coverage metadata and no
  document text;
* the response matches ``contracts/openapi.yaml`` ``DocumentSummary``.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db_session, get_llm_gateway_dep, get_settings_dep
from app.auth import hash_password
from app.core.config import get_settings
from app.core.errors import DependencyError
from app.db.repositories import (
    AuditEventRepository,
    ChunkInput,
    ChunkRepository,
    CollectionRepository,
    DocumentRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.document_summary import (
    CoveredWindow,
    UncoveredReason,
    WindowFailure,
    build_coverage,
    parse_cited_lines,
    plan_windows,
)
from app.domain.entities import Chunk, DocumentStatus, Role
from app.domain.ingestion import SourceLocation
from app.domain.llm import ChatMessage, Completion, TokenUsage
from app.main import create_app
from app.services.prompts.document_summary import (
    MAP_SYSTEM_PROMPT,
    REDUCE_SYSTEM_PROMPT,
)
from tests._audit_helpers import RecordingDurableAuditTransactions
from tests._db_helpers import copy_sqlite_schema

import app.db.models  # noqa: F401  isort: skip — register tables on Base.metadata

_PASSWORD = "devpassword"
_CONTRACT = Path(__file__).parents[2] / "contracts" / "openapi.yaml"
_LINE = re.compile(r"^\[(\d+)\] (.*)$", re.MULTILINE)


# --- Fake model gateway (offline; records every prompt) ----------------------


class FakeSummaryGateway:
    """Deterministic stand-in for ``LLMGateway`` keyed on prompt content.

    Map calls answer one cited note per numbered passage plus two lines that a
    correct implementation must drop (uncited, out-of-range marker). Reduce calls
    turn every numbered note into a cited statement plus the same two kinds of
    noise. Windows are selected for failure by a marker inside their text, so
    concurrency cannot change which window fails.
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        fail_marker: str | None = None,
        truncate_marker: str | None = None,
        slow_marker: str | None = None,
        reduce_mode: str = "ok",
    ) -> None:
        self.enabled = enabled
        self.fail_marker = fail_marker
        self.truncate_marker = truncate_marker
        self.slow_marker = slow_marker
        self.reduce_mode = reduce_mode
        self.map_prompts: list[str] = []
        self.reduce_prompts: list[str] = []

    @property
    def calls(self) -> int:
        return len(self.map_prompts) + len(self.reduce_prompts)

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: str | None = None,
        api_key: str | None = None,
        api_base: str | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        assert max_tokens is not None and max_tokens > 0  # every call is output-bounded
        system, user = messages[0].content, messages[-1].content
        usage = TokenUsage(prompt_tokens=100, completion_tokens=20, total_tokens=120)
        if system == MAP_SYSTEM_PROMPT:
            self.map_prompts.append(user)
            if self.slow_marker and self.slow_marker in user:
                await asyncio.sleep(5)
            if self.fail_marker and self.fail_marker in user:
                raise DependencyError("provider down", code="llm_unavailable")
            notes = [f"- {text.split('.')[0]}. [{n}]" for n, text in _LINE.findall(user)]
            notes += ["- An uncited speculation about revenue.", "- Out of range claim [99]"]
            finish = "length" if self.truncate_marker and self.truncate_marker in user else "stop"
            return Completion(
                content="\n".join(notes), model="fake/model", finish_reason=finish, usage=usage
            )
        assert system == REDUCE_SYSTEM_PROMPT, system
        self.reduce_prompts.append(user)
        if self.reduce_mode == "fail":
            raise DependencyError("provider down", code="llm_unavailable")
        lines = ["## Findings"]
        lines += [f"- {text} [{n}]" for n, text in _LINE.findall(user)]
        lines += ["- An unsupported synthesis claim.", "- Dangling reference [500]"]
        return Completion(
            content="\n".join(lines),
            model="fake/model",
            finish_reason="length" if self.reduce_mode == "length" else "stop",
            usage=usage,
        )


# --- Fixtures ------------------------------------------------------------------


@dataclass
class _Seeded:
    tenant_a: uuid.UUID
    tenant_b: uuid.UUID
    alice: str = "alice@acme.test"
    bob: str = "bob@acme.test"
    carol: str = "carol@globex.test"


@pytest_asyncio.fixture
async def sessionmaker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
        async with factory() as seed:
            tenant_a = await TenantRepository(seed).create(name="Acme")
            tenant_b = await TenantRepository(seed).create(name="Globex")
            for tenant, email in (
                (tenant_a.id, "alice@acme.test"),
                (tenant_a.id, "bob@acme.test"),
                (tenant_b.id, "carol@globex.test"),
            ):
                await UserRepository(seed, tenant).create(
                    email=email, password_hash=hash_password(_PASSWORD), roles=[Role.MEMBER]
                )
            await seed.commit()
        factory.lumen_seeded = _Seeded(tenant_a=tenant_a.id, tenant_b=tenant_b.id)  # type: ignore[attr-defined]
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def seeded(sessionmaker: async_sessionmaker[AsyncSession]) -> _Seeded:
    return sessionmaker.lumen_seeded  # type: ignore[attr-defined, no-any-return]


@pytest.fixture
def gateway() -> FakeSummaryGateway:
    return FakeSummaryGateway()


# Small windows so a handful of chunks spans several model calls.
_TEST_BOUNDS = {
    "document_summary_window_chars": 250,
    "document_summary_max_windows": 12,
    "document_summary_max_chunks": 400,
    "document_summary_concurrency": 2,
    "document_summary_timeout_seconds": 30.0,
}


@pytest.fixture
def app(
    sessionmaker: async_sessionmaker[AsyncSession], gateway: FakeSummaryGateway
) -> Iterator[FastAPI]:
    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with sessionmaker() as session:
            yield session

    base = get_settings()
    application.dependency_overrides[get_db_session] = _override_session
    application.dependency_overrides[get_llm_gateway_dep] = lambda: gateway
    application.dependency_overrides[get_settings_dep] = lambda: base.model_copy(
        update=_TEST_BOUNDS
    )
    yield application
    application.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


def _set_bounds(app: FastAPI, **bounds: Any) -> None:
    base = get_settings()
    app.dependency_overrides[get_settings_dep] = lambda: base.model_copy(
        update={**_TEST_BOUNDS, **bounds}
    )


async def _login(client: AsyncClient, email: str) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": _PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _texts(count: int) -> list[str]:
    """``count`` 100-char chunk texts; the last carries the decisive exception."""
    texts = [f"Part {i} reports metric {i} grew steadily. ".ljust(100, "x") for i in range(count)]
    texts[-1] = "EXCEPTION the warranty excludes units shipped after June. ".ljust(100, "z")
    return texts


async def _seed_document(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    tenant_id: uuid.UUID,
    owner_email: str,
    texts: Sequence[str] = (),
    status: DocumentStatus = DocumentStatus.READY,
    locations: Sequence[SourceLocation] = (),
    outcome: str = "indexed",
) -> uuid.UUID:
    """A document whose chunks are exactly ``texts`` laid end to end."""
    async with sessionmaker() as session:
        owner = await UserRepository(session, tenant_id).get_by_email(owner_email)
        assert owner is not None
        collection = await CollectionRepository(session, tenant_id).create(
            owner_id=owner.id, name=f"c-{uuid.uuid4().hex[:6]}"
        )
        documents = DocumentRepository(session, tenant_id)
        document = await documents.create(
            owner_id=owner.id,
            collection_id=collection.id,
            filename="report.pdf",
            mime_type="application/pdf",
            size_bytes=1000,
            storage_key=f"{tenant_id}/{uuid.uuid4().hex}/report.pdf",
            acl_enforced=False,
        )
        chunks: list[ChunkInput] = []
        cursor = 0
        for text in texts:
            chunks.append(ChunkInput(text=text, char_start=cursor, char_end=cursor + len(text)))
            cursor += len(text)
        if chunks:
            await ChunkRepository(session, tenant_id).replace_for_document(document.id, chunks)
        await documents.set_extraction(
            document.id,
            text="".join(texts),
            locations=locations,
            fingerprint={"schema_version": 1, "source_sha256": "a" * 64},
        )
        await documents.update_ingestion_metadata(document.id, {"ingestion_outcome": outcome})
        await documents.set_status(document.id, status)
        await session.commit()
        return document.id


async def _chunks(
    sessionmaker: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID, document_id: uuid.UUID
) -> list[Chunk]:
    async with sessionmaker() as session:
        return await ChunkRepository(session, tenant_id).list_for_document(document_id)


async def _events(
    sessionmaker: async_sessionmaker[AsyncSession], tenant_id: uuid.UUID
) -> list[Any]:
    async with sessionmaker() as session:
        return await AuditEventRepository(session, tenant_id).list_recent()


def _all_citations(body: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for section in body["sections"] for c in section["citations"]]


def _assert_citations_valid(body: dict[str, Any], chunks: Sequence[Chunk]) -> None:
    """INV-3: every statement cites ≥1 chunk; every citation is a real covered chunk."""
    by_id = {str(c.id): c for c in chunks}
    uncovered = {
        o
        for r in body["coverage"]["uncovered_ranges"]
        for o in range(r["start_ord"], r["end_ord"] + 1)
    }
    assert body["sections"], "expected at least one cited section"
    for section in body["sections"]:
        cited = {c["chunk_id"] for c in section["citations"]}
        assert section["statements"]
        for statement in section["statements"]:
            assert statement["citation_chunk_ids"], statement
            assert set(statement["citation_chunk_ids"]) <= cited
            assert "[" not in statement["text"], "raw markers must not leak"
            assert "uncited" not in statement["text"].lower()
            assert "unsupported" not in statement["text"].lower()
        for citation in section["citations"]:
            chunk = by_id[citation["chunk_id"]]  # KeyError ⇒ fabricated chunk id
            assert citation["ord"] == chunk.ord
            assert (citation["char_start"], citation["char_end"]) == (
                chunk.char_start,
                chunk.char_end,
            )
            assert chunk.text.startswith(citation["snippet"])
            assert chunk.ord not in uncovered, "a citation may only reference a covered chunk"


# --- Happy path: full coverage -----------------------------------------------


async def test_full_multi_chunk_document_is_completely_covered_and_cited(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    gateway: FakeSummaryGateway,
) -> None:
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(6)
    )
    headers = await _login(client, seeded.alice)

    resp = await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    coverage = body["coverage"]
    assert coverage["complete"] is True
    assert coverage["extraction_complete"] is True
    assert coverage["total_chunks"] == coverage["covered_chunks"] == 6
    assert coverage["coverage_ratio"] == 1.0
    assert coverage["uncovered_ranges"] == []
    # 250-char windows hold two 100-char chunks: three map calls + one reduce.
    assert coverage["windows_planned"] == coverage["windows_completed"] == 3
    assert len(gateway.map_prompts) == 3 and len(gateway.reduce_prompts) == 1
    assert body["usage"] == {"model_calls": 4, "prompt_tokens": 400, "completion_tokens": 80}
    assert body["mode"] == "full_read"
    assert body["synthesis_status"] == "synthesized"
    assert body["model"] == "fake/model"
    assert body["document_id"] == str(doc_id)
    assert body["revision"]["source_sha256"] == "a" * 64
    assert body["elapsed_ms"] >= 0

    chunks = await _chunks(sessionmaker, seeded.tenant_a, doc_id)
    _assert_citations_valid(body, chunks)
    # Full read, not top-k: the decisive last chunk reached the model and is cited.
    assert any("EXCEPTION" in prompt for prompt in gateway.map_prompts)
    last = chunks[-1]
    exception = [
        s for section in body["sections"] for s in section["statements"] if "EXCEPTION" in s["text"]
    ]
    assert exception and exception[0]["citation_chunk_ids"] == [str(last.id)]
    # Every chunk was read exactly once across the map prompts.
    for chunk in chunks:
        assert sum(chunk.text in p for p in gateway.map_prompts) == 1


async def test_response_matches_the_frozen_contract(
    client: AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], seeded: _Seeded
) -> None:
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(3)
    )
    headers = await _login(client, seeded.alice)
    resp = await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()

    spec = yaml.safe_load(_CONTRACT.read_text(encoding="utf-8"))
    schemas = spec["components"]["schemas"]
    path = spec["paths"]["/documents/{documentId}/summarize"]["post"]
    assert {"200", "401", "404", "409", "422", "503"} <= set(path["responses"])

    def check(value: dict[str, Any], name: str) -> None:
        schema = schemas[name]
        assert set(schema["required"]) <= value.keys(), name
        assert value.keys() <= schema["properties"].keys(), name

    check(body, "DocumentSummary")
    check(body["coverage"], "DocumentSummaryCoverage")
    check(body["revision"], "DocumentSummaryRevision")
    check(body["usage"], "DocumentSummaryUsage")
    for section in body["sections"]:
        check(section, "DocumentSummarySection")
        for statement in section["statements"]:
            check(statement, "DocumentSummaryStatement")
        for citation in section["citations"]:
            check(citation, "DocumentSummaryCitation")
    reasons = set(schemas["DocumentSummaryUncoveredRange"]["properties"]["reason"]["enum"])
    assert reasons == {r.value for r in UncoveredReason}


async def test_focus_is_carried_into_every_prompt(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    gateway: FakeSummaryGateway,
) -> None:
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(4)
    )
    headers = await _login(client, seeded.alice)
    resp = await client.post(
        f"/api/v1/documents/{doc_id}/summarize",
        headers=headers,
        json={"focus": "Which warranty exceptions apply?"},
    )
    assert resp.status_code == 200, resp.text
    assert all("Which warranty exceptions apply?" in p for p in gateway.map_prompts)
    assert "Which warranty exceptions apply?" in gateway.reduce_prompts[0]


# --- Explicit partial coverage (the issue's negative AC) ----------------------


async def test_request_chunk_budget_reports_exact_uncovered_range(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    gateway: FakeSummaryGateway,
) -> None:
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(7)
    )
    headers = await _login(client, seeded.alice)

    resp = await client.post(
        f"/api/v1/documents/{doc_id}/summarize", headers=headers, json={"max_chunks": 3}
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    coverage = body["coverage"]
    assert coverage["complete"] is False
    assert (coverage["total_chunks"], coverage["covered_chunks"]) == (7, 3)
    assert coverage["coverage_ratio"] == pytest.approx(3 / 7)
    assert coverage["uncovered_ranges"] == [
        {
            "start_ord": 3,
            "end_ord": 6,
            "chunk_count": 4,
            "char_start": 300,
            "char_end": 700,
            "reason": "budget_exhausted",
            "locations": [],
        }
    ]
    # The skipped chunks never reached the model — including the last-page exception.
    assert not any("EXCEPTION" in p for p in gateway.map_prompts)
    _assert_citations_valid(body, await _chunks(sessionmaker, seeded.tenant_a, doc_id))


async def test_window_budget_exhaustion_is_never_complete(
    app: FastAPI,
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    gateway: FakeSummaryGateway,
) -> None:
    _set_bounds(app, document_summary_max_windows=2)
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(6)
    )
    headers = await _login(client, seeded.alice)

    body = (await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)).json()

    coverage = body["coverage"]
    assert coverage["complete"] is False
    assert coverage["windows_planned"] == coverage["windows_completed"] == 2
    assert coverage["covered_chunks"] == 4
    assert [(r["start_ord"], r["end_ord"], r["reason"]) for r in coverage["uncovered_ranges"]] == [
        (4, 5, "budget_exhausted")
    ]
    assert len(gateway.map_prompts) == 2


async def test_provider_error_marks_only_that_window_uncovered(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    app: FastAPI,
    client: AsyncClient,
) -> None:
    gateway = FakeSummaryGateway(fail_marker="Part 2 ")
    app.dependency_overrides[get_llm_gateway_dep] = lambda: gateway
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(6)
    )
    headers = await _login(client, seeded.alice)

    resp = await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    coverage = body["coverage"]
    assert coverage["complete"] is False
    assert coverage["windows_completed"] == 2 and coverage["windows_planned"] == 3
    assert [(r["start_ord"], r["end_ord"], r["reason"]) for r in coverage["uncovered_ranges"]] == [
        (2, 3, "model_error")
    ]
    _assert_citations_valid(body, await _chunks(sessionmaker, seeded.tenant_a, doc_id))


async def test_truncated_window_output_is_discarded_and_uncovered(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    app: FastAPI,
    client: AsyncClient,
) -> None:
    gateway = FakeSummaryGateway(truncate_marker="EXCEPTION")
    app.dependency_overrides[get_llm_gateway_dep] = lambda: gateway
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(4)
    )
    headers = await _login(client, seeded.alice)

    body = (await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)).json()

    assert body["coverage"]["complete"] is False
    assert [
        (r["start_ord"], r["end_ord"], r["reason"]) for r in body["coverage"]["uncovered_ranges"]
    ] == [(2, 3, "output_truncated")]
    # The truncated window's notes never reach the synthesis.
    assert "EXCEPTION" not in gateway.reduce_prompts[0]
    assert all("EXCEPTION" not in s["text"] for sec in body["sections"] for s in sec["statements"])


async def test_deadline_exceeded_windows_are_reported_not_claimed(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    app: FastAPI,
    client: AsyncClient,
) -> None:
    gateway = FakeSummaryGateway(slow_marker="Part 2 ")
    app.dependency_overrides[get_llm_gateway_dep] = lambda: gateway
    _set_bounds(app, document_summary_timeout_seconds=0.5, document_summary_concurrency=1)
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(6)
    )
    headers = await _login(client, seeded.alice)

    resp = await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)

    assert resp.status_code == 200, resp.text
    coverage = resp.json()["coverage"]
    assert coverage["complete"] is False
    assert coverage["covered_chunks"] == 2
    assert [(r["start_ord"], r["end_ord"], r["reason"]) for r in coverage["uncovered_ranges"]] == [
        (2, 5, "deadline_exceeded")
    ]


async def test_extraction_gap_is_reported_per_section_and_never_complete(
    client: AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], seeded: _Seeded
) -> None:
    texts = _texts(2)
    locations = [
        SourceLocation(kind="page", name="Page 1", number=1, char_start=0, char_end=100),
        # An image-only page: extraction produced no text for it.
        SourceLocation(kind="page", name="Page 2", number=2, char_start=100, char_end=100),
        SourceLocation(kind="page", name="Page 3", number=3, char_start=100, char_end=200),
    ]
    doc_id = await _seed_document(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_email=seeded.alice,
        texts=texts,
        locations=locations,
        outcome="partial",
    )
    headers = await _login(client, seeded.alice)

    body = (await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)).json()

    coverage = body["coverage"]
    # Every chunk was read, yet the document was not: the blank page is a gap.
    assert coverage["covered_chunks"] == coverage["total_chunks"] == 2
    assert coverage["extraction_complete"] is False
    assert coverage["complete"] is False
    assert [(s["number"], s["status"]) for s in coverage["sections"]] == [
        (1, "covered"),
        (2, "no_text"),
        (3, "covered"),
    ]
    cited_locations = {
        (loc["kind"], loc["number"]) for c in _all_citations(body) for loc in c["locations"]
    }
    assert cited_locations <= {("page", 1), ("page", 3)}


async def test_reduce_failure_falls_back_to_cited_window_notes(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    app: FastAPI,
    client: AsyncClient,
) -> None:
    gateway = FakeSummaryGateway(reduce_mode="fail")
    app.dependency_overrides[get_llm_gateway_dep] = lambda: gateway
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(4)
    )
    headers = await _login(client, seeded.alice)

    body = (await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)).json()

    assert body["synthesis_status"] == "fallback"
    # Synthesis failing does not change what was read.
    assert body["coverage"]["complete"] is True
    assert len(body["sections"]) == 2  # one per completed window
    _assert_citations_valid(body, await _chunks(sessionmaker, seeded.tenant_a, doc_id))


async def test_truncated_reduce_falls_back(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    app: FastAPI,
    client: AsyncClient,
) -> None:
    gateway = FakeSummaryGateway(reduce_mode="length")
    app.dependency_overrides[get_llm_gateway_dep] = lambda: gateway
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(2)
    )
    headers = await _login(client, seeded.alice)
    body = (await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)).json()
    assert body["synthesis_status"] == "fallback"
    _assert_citations_valid(body, await _chunks(sessionmaker, seeded.tenant_a, doc_id))


async def test_every_window_failing_yields_empty_error_audited_result(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    app: FastAPI,
    client: AsyncClient,
) -> None:
    gateway = FakeSummaryGateway(fail_marker="x")  # every non-final chunk is x-padded
    app.dependency_overrides[get_llm_gateway_dep] = lambda: gateway
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(3)[:2]
    )
    headers = await _login(client, seeded.alice)

    resp = await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["sections"] == []
    assert body["synthesis_status"] == "empty"
    assert body["coverage"]["covered_chunks"] == 0
    assert body["coverage"]["complete"] is False
    assert gateway.reduce_prompts == []  # nothing cited ⇒ no synthesis call
    events = await _events(sessionmaker, seeded.tenant_a)
    summarized = [e for e in events if e.action == "document.summarized"]
    assert len(summarized) == 1 and summarized[0].outcome.value == "error"


# --- INV-1 / INV-2 / INV-4: access ---------------------------------------------


async def test_other_users_document_is_404_with_durable_denial_and_no_model_call(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    gateway: FakeSummaryGateway,
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.bob, texts=_texts(2)
    )
    headers = await _login(client, seeded.alice)

    resp = await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)

    assert resp.status_code == 404
    assert gateway.calls == 0
    denials = [
        e
        for e in durable_audit_ledger.events
        if e.action == "permission.denied" and e.resource_id == str(doc_id)
    ]
    assert len(denials) == 1
    assert denials[0].tenant_id == seeded.tenant_a
    assert denials[0].metadata["attempted_action"] == "document.summarize"
    events = await _events(sessionmaker, seeded.tenant_a)
    assert not any(e.action == "document.summarized" for e in events)


async def test_cross_tenant_document_is_404_and_never_read(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    gateway: FakeSummaryGateway,
) -> None:
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_b, owner_email=seeded.carol, texts=_texts(2)
    )
    headers = await _login(client, seeded.alice)

    resp = await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)

    assert resp.status_code == 404
    assert gateway.calls == 0
    assert not any(
        e.action == "document.summarized" for e in await _events(sessionmaker, seeded.tenant_b)
    )


async def test_missing_document_is_404(client: AsyncClient, seeded: _Seeded) -> None:
    headers = await _login(client, seeded.alice)
    resp = await client.post(f"/api/v1/documents/{uuid.uuid4()}/summarize", headers=headers)
    assert resp.status_code == 404


async def test_invisible_document_is_404_even_when_not_ready_or_llm_unconfigured(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    app: FastAPI,
    client: AsyncClient,
) -> None:
    """The 409/503 gates sit behind visibility: they must not disclose existence."""
    app.dependency_overrides[get_llm_gateway_dep] = lambda: FakeSummaryGateway(enabled=False)
    pending = await _seed_document(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_email=seeded.bob,
        texts=_texts(2),
        status=DocumentStatus.PENDING,
    )
    headers = await _login(client, seeded.alice)
    resp = await client.post(f"/api/v1/documents/{pending}/summarize", headers=headers)
    assert resp.status_code == 404


async def test_unauthenticated_is_401(client: AsyncClient) -> None:
    resp = await client.post(f"/api/v1/documents/{uuid.uuid4()}/summarize")
    assert resp.status_code == 401


async def test_permission_lost_mid_run_returns_404_and_no_summary(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    gateway: FakeSummaryGateway,
    monkeypatch: pytest.MonkeyPatch,
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    import app.services.document_summary_service as module

    real = module.get_permitted_document
    calls = 0

    async def revoked_after_first(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return await real(*args, **kwargs) if calls == 1 else None

    monkeypatch.setattr(module, "get_permitted_document", revoked_after_first)
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(4)
    )
    headers = await _login(client, seeded.alice)

    resp = await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)

    assert resp.status_code == 404
    assert "sections" not in resp.text
    assert gateway.map_prompts  # the model ran before access was lost …
    events = await _events(sessionmaker, seeded.tenant_a)
    assert not any(e.action == "document.summarized" for e in events)  # … no claim made
    assert [
        (e.action, e.resource_id, e.metadata.get("attempted_action"))
        for e in durable_audit_ledger.events
    ] == [("permission.denied", str(doc_id), "document.summarize")]


# --- INV-8: state and input ------------------------------------------------------


@pytest.mark.parametrize("state", [DocumentStatus.PENDING, DocumentStatus.FAILED])
async def test_not_ready_document_is_409_without_model_calls(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    gateway: FakeSummaryGateway,
    state: DocumentStatus,
) -> None:
    doc_id = await _seed_document(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_email=seeded.alice,
        texts=_texts(2),
        status=state,
    )
    headers = await _login(client, seeded.alice)
    resp = await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)
    assert resp.status_code == 409
    assert resp.json()["code"] == "document_not_ready"
    assert gateway.calls == 0


async def test_ready_document_without_text_is_409(
    client: AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], seeded: _Seeded
) -> None:
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, outcome="empty"
    )
    headers = await _login(client, seeded.alice)
    resp = await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)
    assert resp.status_code == 409
    assert resp.json()["code"] == "document_not_summarizable"


async def test_unconfigured_model_is_503_for_a_visible_document(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    app: FastAPI,
    client: AsyncClient,
) -> None:
    app.dependency_overrides[get_llm_gateway_dep] = lambda: FakeSummaryGateway(enabled=False)
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(2)
    )
    headers = await _login(client, seeded.alice)
    resp = await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers)
    assert resp.status_code == 503
    assert resp.json()["code"] == "llm_unconfigured"


@pytest.mark.parametrize(
    "payload",
    [
        {"focus": "x" * 2001},
        {"max_chunks": 0},
        {"unexpected": True},
        {"max_chunks": "many"},
    ],
)
async def test_malformed_body_is_422(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    payload: dict[str, Any],
) -> None:
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(2)
    )
    headers = await _login(client, seeded.alice)
    resp = await client.post(f"/api/v1/documents/{doc_id}/summarize", headers=headers, json=payload)
    assert resp.status_code == 422


async def test_budget_above_deployment_ceiling_is_422(
    app: FastAPI,
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    gateway: FakeSummaryGateway,
) -> None:
    _set_bounds(app, document_summary_max_chunks=5)
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(2)
    )
    headers = await _login(client, seeded.alice)
    resp = await client.post(
        f"/api/v1/documents/{doc_id}/summarize", headers=headers, json={"max_chunks": 6}
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "summary_budget_exceeded"
    assert gateway.calls == 0


# --- INV-6: audit ----------------------------------------------------------------


async def test_summary_emits_durable_document_summarized_audit(
    client: AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], seeded: _Seeded
) -> None:
    doc_id = await _seed_document(
        sessionmaker, tenant_id=seeded.tenant_a, owner_email=seeded.alice, texts=_texts(5)
    )
    headers = await _login(client, seeded.alice)
    resp = await client.post(
        f"/api/v1/documents/{doc_id}/summarize",
        headers=headers,
        json={"max_chunks": 4, "focus": "secret focus phrase"},
    )
    assert resp.status_code == 200, resp.text

    events = [
        e for e in await _events(sessionmaker, seeded.tenant_a) if e.action == "document.summarized"
    ]
    assert len(events) == 1
    event = events[0]
    assert event.resource_type == "document"
    assert event.resource_id == str(doc_id)
    assert event.outcome.value == "allowed"
    async with sessionmaker() as session:
        alice = await UserRepository(session, seeded.tenant_a).get_by_email(seeded.alice)
    assert alice is not None and event.actor_id == alice.id
    meta = event.metadata
    assert meta["total_chunks"] == 5
    assert meta["covered_chunks"] == 4
    assert meta["complete"] is False
    assert meta["uncovered_reasons"] == ["budget_exhausted"]
    assert meta["model_calls"] == 3
    assert meta["focus_provided"] is True
    assert meta["prompt_version"]
    rendered = repr(meta)
    assert "secret focus phrase" not in rendered
    assert "EXCEPTION" not in rendered and "grew steadily" not in rendered


# --- Pure domain policy (no I/O) ---------------------------------------------------


def _chunk(
    ord_: int, text: str, start: int, *, locations: tuple[SourceLocation, ...] = ()
) -> Chunk:
    return Chunk(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        ord=ord_,
        text=text,
        embedding=None,
        char_start=start,
        char_end=start + len(text),
        created_at=datetime.now(UTC),
        source_locations=locations,
    )


def _run(lengths: Sequence[int]) -> list[Chunk]:
    chunks, cursor = [], 0
    for i, n in enumerate(lengths):
        chunks.append(_chunk(i, "a" * n, cursor))
        cursor += n
    return chunks


def test_plan_windows_packs_in_order_and_reports_budget_overflow() -> None:
    chunks = _run([100, 100, 100, 100, 100])
    plan = plan_windows(chunks, max_chunks=4, window_chars=250, max_windows=10)
    assert [[c.ord for c in w.chunks] for w in plan.windows] == [[0, 1], [2, 3]]
    assert [c.ord for c in plan.unplanned] == [4]

    plan = plan_windows(chunks, max_chunks=100, window_chars=250, max_windows=1)
    assert [[c.ord for c in w.chunks] for w in plan.windows] == [[0, 1]]
    assert [c.ord for c in plan.unplanned] == [2, 3, 4]


def test_plan_windows_never_drops_an_oversized_chunk() -> None:
    plan = plan_windows(_run([50, 900, 50]), max_chunks=10, window_chars=100, max_windows=10)
    assert [[c.ord for c in w.chunks] for w in plan.windows] == [[0], [1], [2]]
    assert plan.unplanned == ()


def test_parse_cited_lines_drops_uncited_and_out_of_range() -> None:
    text = "\n".join(
        [
            "- Revenue grew [1].",
            "* Costs fell [2][3]",
            "1. Mixed [2, 9] refs",
            "- No citation here",
            "- Only bad [7]",
            "",
            "NONE",
        ]
    )
    parsed = parse_cited_lines(text, source_count=3)
    assert [(p.text, p.sources) for p in parsed] == [
        ("Revenue grew.", (1,)),
        ("Costs fell", (2, 3)),
        ("Mixed refs", (2,)),
    ]


def test_parse_cited_lines_keeps_headings_and_attaches_statements() -> None:
    parsed = parse_cited_lines("## Risks\n- Late [1]\n## Terms\n- Net 30 [2]", source_count=2)
    assert [(p.heading, p.text, p.sources) for p in parsed] == [
        ("Risks", "Late", (1,)),
        ("Terms", "Net 30", (2,)),
    ]


def test_build_coverage_merges_runs_and_scores_sections() -> None:
    pages = (
        SourceLocation(kind="page", name="1", number=1, char_start=0, char_end=150),
        SourceLocation(kind="page", name="2", number=2, char_start=150, char_end=300),
        SourceLocation(kind="page", name="3", number=3, char_start=300, char_end=400),
    )
    chunks = _run([100, 100, 100, 100])
    coverage = build_coverage(
        chunks,
        covered=[CoveredWindow(index=0, chunks=tuple(chunks[:2]))],
        failed=[WindowFailure(chunks=(chunks[2],), reason=UncoveredReason.MODEL_ERROR)],
        unplanned=(chunks[3],),
        windows_planned=2,
        locations=pages,
        extraction_complete=True,
    )
    assert coverage.complete is False
    assert (coverage.total_chunks, coverage.covered_chunks) == (4, 2)
    assert [(r.start_ord, r.end_ord, r.reason) for r in coverage.uncovered_ranges] == [
        (2, 2, UncoveredReason.MODEL_ERROR),
        (3, 3, UncoveredReason.BUDGET_EXHAUSTED),
    ]
    assert [r.locations for r in coverage.uncovered_ranges] == [(pages[1],), (pages[2],)]
    assert [(s.location.number, s.status) for s in coverage.sections] == [
        (1, "covered"),
        (2, "partial"),
        (3, "uncovered"),
    ]


def test_build_coverage_complete_only_when_everything_read() -> None:
    chunks = _run([10, 10])
    window = CoveredWindow(index=0, chunks=tuple(chunks))
    full = build_coverage(
        chunks,
        covered=[window],
        failed=[],
        unplanned=(),
        windows_planned=1,
        locations=(),
        extraction_complete=True,
    )
    assert full.complete is True and full.coverage_ratio == 1.0
    gap = build_coverage(
        chunks,
        covered=[window],
        failed=[],
        unplanned=(),
        windows_planned=1,
        locations=(),
        extraction_complete=False,
    )
    assert gap.complete is False
