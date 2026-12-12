"""Regression and security tests for Run Detail structured tool I/O (#599).

Covers:
1. Pure domain redaction, bounding/truncation accounting, state classification
   (present / empty / missing / redacted / truncated / failed / denied), schema-
   annotated secret redaction, document-body redaction, and UUID-verified typed
   references (artifact / code_run).
2. Write-time sanitization in :class:`RunTranscriptSink` (raw secrets never
   persist into ``run_steps``).
3. Read-time serialization on ``GET /api/v1/runs/{runId}`` (including legacy
   unredacted rows), contract parity with ``contracts/openapi.yaml``, and
   mandatory negatives: cross-tenant (INV-1), non-owner (INV-2), and
   unauthenticated (INV-4).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import pytest_asyncio
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db_session
from app.auth import hash_password
from app.db.repositories import (
    AssistantRepository,
    AssistantVersionRepository,
    AuditEventRepository,
    RunRepository,
    RunStepRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.entities import (
    AssistantStatus,
    AutonomyLevel,
    KnowledgeScope,
    Role,
    RunStatus,
    RunStepKind,
    RunTrigger,
)
from app.domain.tool_step_detail import (
    MAX_DETAIL_BYTES,
    ToolPayloadState,
    ToolStepPhase,
    ToolStepStatus,
    build_tool_step_detail,
    sanitize_step_payload,
    sanitize_tool_payload,
)
from app.main import create_app
from app.realtime import envelopes
from app.services.assistants_service import config_from_assistant
from app.services.run_sink import RunTranscriptSink
from tests._db_helpers import copy_sqlite_schema

import app.db.models  # noqa: F401  isort: skip

_PASSWORD = "devpassword"


# --- Pure domain tests (zero mocks) -----------------------------------------


def test_sanitize_preserves_safe_nested_payload() -> None:
    raw = {
        "query": "Q3 revenue breakdown",
        "filters": {"region": "EMEA", "years": [2025, 2026]},
        "limit": 10,
    }
    sanitized = sanitize_tool_payload(raw, tool_name="search_passages")
    assert sanitized.state is ToolPayloadState.PRESENT
    assert sanitized.redacted is False
    assert sanitized.truncated is False
    assert sanitized.data == raw
    assert sanitized.original_bytes is not None
    assert sanitized.retained_bytes == sanitized.original_bytes


def test_sanitize_distinguishes_missing_and_empty() -> None:
    missing = sanitize_tool_payload(None, tool_name="search_passages")
    assert missing.state is ToolPayloadState.MISSING
    assert missing.data is None
    assert missing.redacted is False
    assert missing.truncated is False

    empty = sanitize_tool_payload({}, tool_name="search_passages")
    assert empty.state is ToolPayloadState.EMPTY
    assert empty.data == {}
    assert empty.redacted is False
    assert empty.truncated is False


def test_sanitize_redacts_secrets_schema_fields_and_document_bodies() -> None:
    secret_pw = "super-secret-password-9988"
    secret_bearer = "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.signaturetoken123456"
    secret_sk = "sk-live-9876543210abcdef123456"
    schema_secret = "custom-pin-value-7741"
    raw_doc_body = "Confidential M&A draft full document body that must never leak."

    raw = {
        "query": "safe query",
        "api_key": secret_sk,
        "nested": {
            "password": secret_pw,
            "headers": {"Authorization": secret_bearer, "X-Trace": "trace-42"},
        },
        "custom_pin": schema_secret,
        "note": f"prefix {secret_sk} suffix",
        "document_body": raw_doc_body,
    }
    schema = {
        "type": "object",
        "properties": {
            "custom_pin": {"type": "string", "writeOnly": True},
        },
    }
    sanitized = sanitize_tool_payload(raw, tool_name="mcp:srv-1:query", json_schema=schema)
    assert sanitized.state is ToolPayloadState.REDACTED
    assert sanitized.redacted is True
    assert sanitized.truncated is False
    dumped = json.dumps(sanitized.data)
    for forbidden in (secret_pw, secret_bearer, secret_sk, schema_secret, raw_doc_body):
        assert forbidden not in dumped
    assert sanitized.data is not None
    assert sanitized.data["query"] == "safe query"
    assert sanitized.data["api_key"] == "[REDACTED]"
    assert sanitized.data["custom_pin"] == "[REDACTED]"
    assert sanitized.data["document_body"] == "[REDACTED]"
    assert sanitized.data["nested"]["headers"]["X-Trace"] == "trace-42"  # type: ignore[index]
    assert "api_key" in sanitized.redacted_fields
    assert "custom_pin" in sanitized.redacted_fields
    assert "document_body" in sanitized.redacted_fields
    # Field names only — never leak secret values in redacted_fields.
    assert secret_pw not in str(sanitized.redacted_fields)


def test_sanitize_redacts_write_file_content_body_but_keeps_metadata() -> None:
    body = "Full private board deck markdown body"
    sanitized = sanitize_tool_payload(
        {"filename": "report.md", "content_type": "text/markdown", "content": body},
        tool_name="write_file",
    )
    assert sanitized.redacted is True
    assert sanitized.data is not None
    assert sanitized.data["filename"] == "report.md"
    assert sanitized.data["content_type"] == "text/markdown"
    assert sanitized.data["content"] == "[REDACTED]"
    assert body not in json.dumps(sanitized.data)


def test_sanitize_truncates_oversized_payload_with_byte_counts() -> None:
    oversized = {
        "rows": [{"index": i, "description": f"row-{i}-" + ("x" * 180)} for i in range(80)],
        "deep": {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": "too deep"}}}}}}}},
    }
    sanitized = sanitize_tool_payload(oversized, tool_name="mcp:srv-1:export")
    assert sanitized.truncated is True
    assert sanitized.state is ToolPayloadState.TRUNCATED
    assert sanitized.original_bytes is not None
    assert sanitized.retained_bytes is not None
    assert sanitized.original_bytes > sanitized.retained_bytes
    assert sanitized.retained_bytes <= MAX_DETAIL_BYTES


def test_build_tool_step_detail_extracts_typed_refs_and_statuses() -> None:
    code_run_id = str(uuid.uuid4())
    artifact_id = str(uuid.uuid4())
    detail = build_tool_step_detail(
        kind=RunStepKind.TOOL_RESULT,
        payload={
            "callId": "call-py-1",
            "tool": "run_python",
            "ok": True,
            "hitCount": 0,
            "durationMs": 412,
            "summary": "Python exited 0",
            "payload": {
                "runId": code_run_id,
                "status": "succeeded",
                "exitCode": 0,
                "artifactIds": [artifact_id, "not-a-uuid"],
            },
        },
        risk_tier="T2",
        requires_approval=True,
    )
    assert detail.tool == "run_python"
    assert detail.call_id == "call-py-1"
    assert detail.phase is ToolStepPhase.RESULT
    assert detail.status is ToolStepStatus.OK
    assert detail.duration_ms == 412
    assert detail.risk_tier == "T2"
    assert detail.requires_approval is True
    assert detail.result is not None
    assert detail.result.state is ToolPayloadState.PRESENT
    ref_pairs = [(r.kind, r.id) for r in detail.references]
    assert ("code_run", code_run_id) in ref_pairs
    assert ("artifact", artifact_id) in ref_pairs
    assert all(r.id != "not-a-uuid" for r in detail.references)

    denied = build_tool_step_detail(
        kind=RunStepKind.TOOL_RESULT,
        payload={
            "callId": "call-py-2",
            "tool": "run_python",
            "ok": False,
            "hitCount": 0,
            "error": "approval_denied",
            "deniedReason": "approval_headless_unavailable",
            "summary": "approval denied: approval_headless_unavailable",
        },
    )
    assert denied.status is ToolStepStatus.DENIED
    assert denied.error == "approval_denied"
    assert denied.denied_reason == "approval_headless_unavailable"


# --- Write-time sink sanitization -------------------------------------------


async def test_run_transcript_sink_sanitizes_before_persisting() -> None:
    """Raw secrets in tool_call args must never be written into run_steps."""
    captured: list[dict[str, object]] = []

    class _FakeSteps:
        async def add(
            self,
            *,
            run_id: uuid.UUID,
            seq: int,
            kind: RunStepKind,
            payload: dict[str, object],
        ) -> None:
            captured.append({"seq": seq, "kind": kind, "payload": payload})

    class _FakeRuns:
        pass

    secret = "sk-live-secret-token-should-never-persist"
    sink = RunTranscriptSink(stream_id="s1")
    await sink.publish(
        "s1",
        envelopes.event(
            "s1",
            1,
            name="tool_call",
            data={
                "callId": "c1",
                "tool": "mcp:srv-1:call",
                "args": {"query": "revenue", "api_key": secret},
            },
        ),
    )
    await sink.persist(
        runs=_FakeRuns(),  # type: ignore[arg-type]
        steps=_FakeSteps(),  # type: ignore[arg-type]
        run_id=uuid.uuid4(),
    )
    assert len(captured) == 1
    persisted = captured[0]["payload"]
    assert isinstance(persisted, dict)
    assert secret not in json.dumps(persisted)
    assert persisted["args"] == {"query": "revenue", "api_key": "[REDACTED]"}
    assert persisted.get("argsMeta", {}).get("redacted") is True  # type: ignore[union-attr]


def test_sanitize_step_payload_preserves_existing_truncation_metadata() -> None:
    """Re-sanitizing an already-persisted truncated step keeps originalBytes."""
    raw = {
        "callId": "c1",
        "tool": "mcp:srv-1:big",
        "args": {"blob": "a" * 12_000},
    }
    first = sanitize_step_payload(RunStepKind.TOOL_CALL, raw)
    second = sanitize_step_payload(RunStepKind.TOOL_CALL, first)
    first_meta = first["argsMeta"]
    second_meta = second["argsMeta"]
    assert isinstance(first_meta, dict) and isinstance(second_meta, dict)
    assert second_meta["truncated"] is True
    assert second_meta["originalBytes"] == first_meta["originalBytes"]


# --- End-to-end API tests (GET /api/v1/runs/{runId}) ------------------------


class _ApiSeeded:
    def __init__(
        self,
        *,
        tenant_a: uuid.UUID,
        alice_run: uuid.UUID,
        code_run_id: uuid.UUID,
        artifact_id: uuid.UUID,
        secret_value: str,
    ) -> None:
        self.tenant_a = tenant_a
        self.alice_run = alice_run
        self.code_run_id = code_run_id
        self.artifact_id = artifact_id
        self.secret_value = secret_value
        self.alice_email = "alice@acme.test"
        self.bob_email = "bob@acme.test"
        self.carol_email = "carol@globex.test"


@pytest_asyncio.fixture
async def api_sessionmaker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as seed:
            ta = await TenantRepository(seed).create(name="Acme")
            tb = await TenantRepository(seed).create(name="Globex")
            alice = await UserRepository(seed, ta.id).create(
                email="alice@acme.test", password_hash=hash_password(_PASSWORD), roles=[Role.MEMBER]
            )
            bob = await UserRepository(seed, ta.id).create(
                email="bob@acme.test", password_hash=hash_password(_PASSWORD), roles=[Role.MEMBER]
            )
            await UserRepository(seed, tb.id).create(
                email="carol@globex.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            assistants = AssistantRepository(seed, ta.id)
            assistant = await assistants.create(
                owner_id=alice.id,
                name="Ops Analyst",
                knowledge_scope=KnowledgeScope.empty(),
                tool_allowlist=("search_passages", "run_python"),
                autonomy_level=AutonomyLevel.SUGGEST,
                backup_owner_id=bob.id,
            )
            await assistants.update(assistant.id, fields={"status": AssistantStatus.PUBLISHED})
            published = await assistants.get(assistant.id)
            version = await AssistantVersionRepository(seed, ta.id).add(
                assistant_id=assistant.id,
                version=1,
                author_id=alice.id,
                config=config_from_assistant(published),
            )
            runs_a = RunRepository(seed, ta.id)
            steps_a = RunStepRepository(seed, ta.id)
            run = await runs_a.create(
                owner_id=alice.id,
                assistant_id=assistant.id,
                assistant_version_id=version.id,
                trigger=RunTrigger.MANUAL,
                inputs={"prompt": "Analyze Q3 metrics"},
            )
            await runs_a.mark_terminal(
                run.id,
                status=RunStatus.SUCCEEDED,
                finished_at=run.created_at,
                summary="Analysis complete.",
            )

            secret_val = "sk-live-never-expose-9876543210"
            code_run_id = uuid.uuid4()
            artifact_id = uuid.uuid4()

            # Step 0: legacy unredacted tool_call with nested safe args + secret field
            await steps_a.add(
                run_id=run.id,
                seq=0,
                kind=RunStepKind.TOOL_CALL,
                payload={
                    "callId": "call-1",
                    "tool": "mcp:srv-1:metrics",
                    "args": {
                        "filters": {"quarter": "Q3", "departments": ["eng", "sales"]},
                        "api_key": secret_val,
                    },
                },
            )
            # Step 1: oversized tool_result with typed references
            await steps_a.add(
                run_id=run.id,
                seq=1,
                kind=RunStepKind.TOOL_RESULT,
                payload={
                    "callId": "call-1",
                    "tool": "run_python",
                    "ok": True,
                    "hitCount": 0,
                    "durationMs": 250,
                    "summary": "Python exited 0",
                    "payload": {
                        "runId": str(code_run_id),
                        "artifactIds": [str(artifact_id)],
                        "notes": "z" * 10_500,
                    },
                },
            )
            # Step 2: empty args tool_call
            await steps_a.add(
                run_id=run.id,
                seq=2,
                kind=RunStepKind.TOOL_CALL,
                payload={"callId": "call-2", "tool": "search_passages", "args": {}},
            )
            # Step 3: denied tool_result
            await steps_a.add(
                run_id=run.id,
                seq=3,
                kind=RunStepKind.TOOL_RESULT,
                payload={
                    "callId": "call-2",
                    "tool": "search_passages",
                    "ok": False,
                    "hitCount": 0,
                    "error": "tool_not_permitted",
                    "summary": "tool not permitted",
                },
            )
            await steps_a.add(
                run_id=run.id,
                seq=4,
                kind=RunStepKind.DELTA,
                payload={"text": "Final answer."},
            )
            await seed.commit()
            factory.lumen_seeded = _ApiSeeded(  # type: ignore[attr-defined]
                tenant_a=ta.id,
                alice_run=run.id,
                code_run_id=code_run_id,
                artifact_id=artifact_id,
                secret_value=secret_val,
            )
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def api_app(api_sessionmaker: async_sessionmaker[AsyncSession]) -> Iterator[FastAPI]:
    application = create_app()

    async def _session_override() -> AsyncIterator[AsyncSession]:
        async with api_sessionmaker() as session:
            yield session

    application.dependency_overrides[get_db_session] = _session_override
    yield application
    application.dependency_overrides.clear()


@pytest_asyncio.fixture
async def api_client(api_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=api_app), base_url="http://test") as ac:
        yield ac


async def _login(client: AsyncClient, email: str) -> str:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": _PASSWORD})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["access_token"])


async def test_get_run_exposes_redacted_bounded_tool_detail_matching_contract(
    api_client: AsyncClient,
    api_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    seeded: _ApiSeeded = api_sessionmaker.lumen_seeded  # type: ignore[attr-defined]
    token = await _login(api_client, seeded.alice_email)
    resp = await api_client.get(
        f"/api/v1/runs/{seeded.alice_run}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    # Raw secret MUST NEVER appear anywhere in the serialized response.
    assert seeded.secret_value not in resp.text

    body = resp.json()
    steps = body["steps"]
    assert len(steps) == 5

    # Validate Run response against frozen contracts/openapi.yaml (#/components/schemas/Run)
    root = Path(__file__).resolve().parents[2]
    spec = yaml.safe_load((root / "contracts" / "openapi.yaml").read_text(encoding="utf-8"))
    validator_schema: dict[str, Any] = {
        "$ref": "#/components/schemas/Run",
        "components": spec["components"],
    }
    jsonschema.validate(instance=body, schema=validator_schema)

    # Step 0: redacted tool_call
    s0 = steps[0]
    assert s0["payload"]["args"]["api_key"] == "[REDACTED]"
    assert s0["payload"]["args"]["filters"] == {"quarter": "Q3", "departments": ["eng", "sales"]}
    td0 = s0["tool_detail"]
    assert td0["tool"] == "mcp:srv-1:metrics"
    assert td0["call_id"] == "call-1"
    assert td0["phase"] == "call"
    assert td0["status"] == "called"
    assert td0["arguments"]["state"] == "redacted"
    assert td0["arguments"]["redacted"] is True
    assert "api_key" in td0["arguments"]["redacted_fields"]
    assert td0["arguments"]["data"]["filters"]["quarter"] == "Q3"

    # Step 1: truncated tool_result with typed references and risk tier
    s1 = steps[1]
    td1 = s1["tool_detail"]
    assert td1["tool"] == "run_python"
    assert td1["phase"] == "result"
    assert td1["status"] == "ok"
    assert td1["duration_ms"] == 250
    assert td1["risk_tier"] == "T2"
    assert td1["requires_approval"] is True
    assert td1["result"]["state"] == "truncated"
    assert td1["result"]["truncated"] is True
    assert td1["result"]["original_bytes"] > td1["result"]["retained_bytes"]
    ref_set = {(r["kind"], r["id"]) for r in td1["references"]}
    assert ("code_run", str(seeded.code_run_id)) in ref_set
    assert ("artifact", str(seeded.artifact_id)) in ref_set

    # Step 2: empty args tool_call
    td2 = steps[2]["tool_detail"]
    assert td2["arguments"]["state"] == "empty"
    assert td2["arguments"]["data"] == {}

    # Step 3: denied tool_result with missing structured payload
    td3 = steps[3]["tool_detail"]
    assert td3["status"] == "denied"
    assert td3["error"] == "tool_not_permitted"
    assert td3["result"]["state"] == "missing"

    # Step 4: delta step has no tool_detail
    assert "tool_detail" not in steps[4]

    # Audit trail must never carry any raw secret
    async with api_sessionmaker() as check:
        events = await AuditEventRepository(check, seeded.tenant_a).list_recent(limit=50)
    assert seeded.secret_value not in str([e.metadata for e in events])


async def test_get_run_tool_detail_denies_cross_tenant_non_owner_and_unauth(
    api_client: AsyncClient,
    api_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """INV-1/INV-2/INV-4: foreign tenant or non-owner -> 404; no token -> 401."""
    seeded: _ApiSeeded = api_sessionmaker.lumen_seeded  # type: ignore[attr-defined]

    # Unauthenticated -> 401
    unauth = await api_client.get(f"/api/v1/runs/{seeded.alice_run}")
    assert unauth.status_code == 401
    assert seeded.secret_value not in unauth.text

    # Same-tenant non-owner (Bob) -> 404 (INV-2)
    bob_token = await _login(api_client, seeded.bob_email)
    bob_resp = await api_client.get(
        f"/api/v1/runs/{seeded.alice_run}",
        headers={"Authorization": f"Bearer {bob_token}"},
    )
    assert bob_resp.status_code == 404
    assert "mcp:srv-1:metrics" not in bob_resp.text
    assert seeded.secret_value not in bob_resp.text

    # Cross-tenant (Carol) -> 404 (INV-1)
    carol_token = await _login(api_client, seeded.carol_email)
    carol_resp = await api_client.get(
        f"/api/v1/runs/{seeded.alice_run}",
        headers={"Authorization": f"Bearer {carol_token}"},
    )
    assert carol_resp.status_code == 404
    assert "mcp:srv-1:metrics" not in carol_resp.text
    assert seeded.secret_value not in carol_resp.text
