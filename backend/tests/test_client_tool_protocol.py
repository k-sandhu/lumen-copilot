"""Comprehensive offline tests for remote-to-local client tool protocol (ADR-0045, #1118).

Covers:
1. Built-in local tool catalog structural invariants (``execution_target="client"``,
   ``default_offered=False``, closed schemas, absent from ``default_allowlist``).
2. End-to-end interactive client tool dispatch → ``event:client_tool_request`` →
   stateless ``POST /api/v1/chat/streams/{stream_id}/tool-results/{call_id}`` →
   ``ToolResult`` returned to ``ChatRuntime``, with content-free ``local_tool.*``
   audit events (``INV-6``) and ephemeral owner-only ``L#`` local citations
   (``event:local_citation``) that never leak into ``source_handles``, corpus, or
   shared memory (``ADR-0042``).
3. Live stdout/stderr streaming via ``POST .../tool-results/{call_id}/output`` →
   ``event:code_output`` correlated by ``runId`` and ``callId`` with monotonic ``seq``.
4. Mandatory negative tests (ADR-0045 AC-N / INV-1..INV-8):
   - Headless runs exclude all ``client`` tools (absent from offered specs; direct
     invocation → ``tool_not_permitted``).
   - Single-lane subagents (``corpus``, ``web``, ``sql``) exclude all ``client`` tools.
   - Unadvertised local tool refused (``tool_not_permitted``).
   - Tenant-disabled local tool excluded and refused.
   - Cross-tenant and same-tenant non-owner POST to ``tool-results`` and ``output`` →
     opaque ``404`` (``INV-1``/``INV-2``) + durable ``permission.denied`` audit.
   - Mismatched ``args_hash`` → ``409 Conflict`` + ``local_tool.denied`` audit.
   - Duplicate ``call_id`` (single-use correlation) → ``409 Conflict``.
   - Sandbox mode downgrade claim → ``409 Conflict`` + ``local_tool.denied`` audit.
   - Stop cancellation immediately emits ``event:client_tool_cancel`` and resolves cleanly.
   - Fabricated ``[L99]`` handle triggers ``NO_SOURCES_FALLBACK``.
   - Raw OS path in ``client_capabilities.mounted_workspace_labels`` → ``422``.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_backplane_dep, get_db_session, get_durable_audit_transactions_dep
from app.auth import hash_password
from app.auth.principal import Principal
from app.db import models
from app.db.audit_transactions import DurableAuditTransactions
from app.db.repositories import (
    AuditEventRepository,
    ChatSessionRepository,
    TenantRepository,
    TenantToolPolicyRepository,
    ToolInvocationRepository,
    UserRepository,
)
from app.domain.audit import AuditAction, AuditActor
from app.domain.client_tools import (
    ClientCapabilities,
    PendingClientToolCall,
    SingleLaneKind,
    WorkspaceRootInfo,
)
from app.domain.entities import Role
from app.domain.llm import ChatMessage, StreamEvent, ToolCall, ToolSpec
from app.domain.tools import (
    ERROR_NOT_PERMITTED,
    ERROR_TOOL_CANCELLED,
    RiskTier,
    ToolHandlerResult,
)
from app.realtime.backplane import InMemoryBackplane, StreamOwner
from app.services.assistant_runtime import AssistantRunConfig
from app.services.audit import AuditSink
from app.services.chat_runtime import ChatRuntime
from app.services.prompts import GROUNDED_SYSTEM_PROMPT, NO_SOURCES_FALLBACK
from app.services.tools.builtins.local_tools import (
    LOCAL_EXEC,
    LOCAL_FS_LIST,
    LOCAL_FS_PATCH,
    LOCAL_FS_READ,
    LOCAL_FS_SEARCH,
    LOCAL_FS_WRITE,
    LOCAL_TOOL_NAMES,
)
from app.services.tools.client_bridge import (
    ClientAwareApprovalGate,
    ClientToolBridge,
    filter_client_tool_names,
)
from app.services.tools.handles import EvidenceHandles, select_cited_handles
from app.services.tools.registry import default_allowlist, get_tool, registered_names
from app.services.tools.runner import ToolRunner, hash_args
from app.services.tools.types import DenyAllApprovalGate, ToolContext, ToolDefinition
from tests._db_helpers import copy_sqlite_schema

import app.db.models  # noqa: F401  isort: skip

_PASSWORD = "devpassword"
_SECRET_SNIPPET = "TOP_SECRET_LOCAL_FILE_TOKEN_987654321"


@dataclass
class _Seeded:
    tenant_a: uuid.UUID
    tenant_b: uuid.UUID
    owner_a_id: uuid.UUID
    other_a_id: uuid.UUID
    user_b_id: uuid.UUID
    owner_a_email: str
    other_a_email: str
    user_b_email: str
    session_a_id: uuid.UUID


class _FakeRetrieval:
    async def search(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []

    async def permitted_document_names(self, *args: Any, **kwargs: Any) -> dict[uuid.UUID, str]:
        return {}

    async def valid_chunk_pairs(self, *args: Any, **kwargs: Any) -> dict[uuid.UUID, uuid.UUID]:
        return {}

    async def read_passages(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []


class _ScriptedGateway:
    """Deterministic multi-turn LLM gateway fake capturing offered ToolSpecs."""

    def __init__(self, turns: Sequence[Sequence[StreamEvent]]) -> None:
        self._turns = [list(t) for t in turns]
        self.calls: list[dict[str, Any]] = []

    async def stream_tools(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolSpec],
        model: str | None = None,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[StreamEvent]:
        turn_index = len(self.calls)
        self.calls.append(
            {
                "messages": list(messages),
                "tools": list(tools),
                "tool_names": [t.name for t in tools],
                "model": model,
                "tool_choice": tool_choice,
            }
        )
        events = (
            self._turns[turn_index]
            if turn_index < len(self._turns)
            else [StreamEvent(text="Done."), StreamEvent(finish_reason="stop")]
        )
        for ev in events:
            yield ev


@pytest_asyncio.fixture
async def sessionmaker(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'client_tool_protocol.db'}"
    engine = create_async_engine(db_url)
    audit_engine = create_async_engine(db_url)
    durable_audit = DurableAuditTransactions(audit_engine, operation_timeout_seconds=5.0)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("PRAGMA journal_mode=WAL"))
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as seed:
            tenant_a = await TenantRepository(seed).create(name="Acme")
            tenant_b = await TenantRepository(seed).create(name="Globex")
            owner_a = await UserRepository(seed, tenant_a.id).create(
                email="owner@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            other_a = await UserRepository(seed, tenant_a.id).create(
                email="other@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            user_b = await UserRepository(seed, tenant_b.id).create(
                email="user@globex.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            chat_session = await ChatSessionRepository(seed, tenant_a.id).create(
                owner_id=owner_a.id,
                title="Desktop chat",
                model="test-model",
            )
            await seed.commit()
        factory.lumen_durable_audit = durable_audit  # type: ignore[attr-defined]
        factory.lumen_seeded = _Seeded(  # type: ignore[attr-defined]
            tenant_a=tenant_a.id,
            tenant_b=tenant_b.id,
            owner_a_id=owner_a.id,
            other_a_id=other_a.id,
            user_b_id=user_b.id,
            owner_a_email="owner@acme.test",
            other_a_email="other@acme.test",
            user_b_email="user@globex.test",
            session_a_id=chat_session.id,
        )
        yield factory
    finally:
        await durable_audit.dispose()
        await engine.dispose()


@pytest.fixture
def seeded(sessionmaker: async_sessionmaker[AsyncSession]) -> _Seeded:
    return sessionmaker.lumen_seeded  # type: ignore[attr-defined, no-any-return]


@pytest.fixture
def backplane() -> InMemoryBackplane:
    return InMemoryBackplane()


@pytest.fixture
def app(
    sessionmaker: async_sessionmaker[AsyncSession],
    backplane: InMemoryBackplane,
) -> Iterator[FastAPI]:
    from app.main import create_app

    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with sessionmaker() as session:
            yield session

    application.dependency_overrides[get_db_session] = _override_session
    application.dependency_overrides[get_backplane_dep] = lambda: backplane
    durable_audit = sessionmaker.lumen_durable_audit  # type: ignore[attr-defined]
    application.dependency_overrides[get_durable_audit_transactions_dep] = lambda: durable_audit
    yield application
    application.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def _login(client: AsyncClient, email: str) -> str:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": _PASSWORD})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["access_token"])


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _desktop_caps(
    tools: Sequence[str] = (LOCAL_FS_LIST, LOCAL_FS_SEARCH, LOCAL_FS_READ, LOCAL_EXEC),
    *,
    approval_mode: str = "auto_approve",
    sandbox_mode: str = "workspace_scoped",
) -> ClientCapabilities:
    return ClientCapabilities(
        device_id="device-win-001",
        platform="windows",
        advertised_tools=frozenset(tools),
        mounted_workspace_labels=("lumen-copilot",),
        workspace_roots=(WorkspaceRootInfo(id="ws_01", label="lumen-copilot", read_only=False),),
        local_approval_mode=approval_mode,  # type: ignore[arg-type]
        local_sandbox_mode=sandbox_mode,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# 1. Structural & catalog invariants
# ---------------------------------------------------------------------------


def test_local_builtin_tools_registered_with_client_target_and_off_default() -> None:
    """All six built-in local tools are registered, client-targeted, and off default_allowlist."""
    expected = {
        LOCAL_FS_LIST,
        LOCAL_FS_SEARCH,
        LOCAL_FS_READ,
        LOCAL_FS_WRITE,
        LOCAL_FS_PATCH,
        LOCAL_EXEC,
    }
    assert expected == LOCAL_TOOL_NAMES
    assert expected <= registered_names()
    assert expected.isdisjoint(default_allowlist())

    for name in expected:
        defn = get_tool(name)
        assert defn.execution_target == "client"
        assert defn.default_offered is False
        assert defn.json_schema.get("additionalProperties") is False
        for prop_name, prop in defn.json_schema.get("properties", {}).items():
            assert prop.get("description"), f"{name}.{prop_name} missing description"

    # Read tools are T0; write/exec tools are T2 + requires_approval=True (INV-7).
    for name in (LOCAL_FS_LIST, LOCAL_FS_SEARCH, LOCAL_FS_READ):
        defn = get_tool(name)
        assert defn.risk_tier is RiskTier.T0
        assert defn.read_only is True
        assert defn.requires_approval is False
    for name in (LOCAL_FS_WRITE, LOCAL_FS_PATCH, LOCAL_EXEC):
        defn = get_tool(name)
        assert defn.risk_tier is RiskTier.T2
        assert defn.read_only is False
        assert defn.requires_approval is True


def test_client_tool_cannot_set_default_offered_true() -> None:
    """Structural guard: an execution_target='client' tool must never set default_offered=True."""

    async def _noop(args: dict[str, Any], ctx: ToolContext) -> ToolHandlerResult:
        return ToolHandlerResult(content="ok")

    with pytest.raises(ValueError, match="default_offered=False"):
        ToolDefinition(
            name="local.bad",
            description="bad",
            json_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=_noop,
            default_offered=True,
            execution_target="client",
        )


def test_local_handles_are_ephemeral_and_selected_in_order() -> None:
    """L# handles live in ephemeral_entries (never created) and obey select_cited_handles."""
    handles = EvidenceHandles()
    h1 = handles.local(
        workspace_root_label="lumen-copilot",
        relative_path="backend/app/auth/jwt.py",
        line_start=10,
        line_end=25,
        content_sha256="a" * 64,
        snippet="def verify_token(): pass",
        device_id="device-1",
    )
    assert h1 == "L1"
    assert "L1" in handles.ephemeral_entries
    assert "L1" not in handles.created

    cleaned, selected = select_cited_handles("Verified in [L1] and fabricated [L99].", {"L1"})
    assert selected == ["L1"]
    assert cleaned != "Verified in [L1] and fabricated [L99]."
    assert "[L99]" not in cleaned


# ---------------------------------------------------------------------------
# 2. End-to-end interactive client tool dispatch + REST callback + L# citations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2e_interactive_client_tool_dispatch_callback_and_ephemeral_local_citation(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    backplane: InMemoryBackplane,
    seeded: _Seeded,
) -> None:
    """Full flow: ChatRuntime dispatches local.fs.read → event:client_tool_request →
    desktop POSTs /tool-results/{call_id} → L# handle minted & emitted via
    event:local_citation → audit is content-free → zero corpus/source_handles leak.
    """
    stream_id = f"stream-{uuid.uuid4().hex}"
    principal = Principal(
        user_id=seeded.owner_a_id,
        tenant_id=seeded.tenant_a,
        roles=(Role.MEMBER,),
    )
    await backplane.bind_owner(
        stream_id, StreamOwner(owner_id=seeded.owner_a_id, tenant_id=seeded.tenant_a)
    )
    token = await _login(client, seeded.owner_a_email)

    tool_args = {
        "workspace_root_id": "ws_01",
        "relative_path": "backend/app/auth/jwt.py",
        "line_start": 12,
        "line_end": 20,
    }
    gateway = _ScriptedGateway(
        turns=[
            [
                StreamEvent(
                    tool_calls=(
                        ToolCall(id="call-local-read-1", name=LOCAL_FS_READ, arguments=tool_args),
                    ),
                    finish_reason="tool_calls",
                )
            ],
            [
                StreamEvent(text="The token verifier checks expiry cleanly [L1]."),
                StreamEvent(finish_reason="stop"),
            ],
        ]
    )
    runtime = ChatRuntime(
        sessionmaker=sessionmaker,
        gateway=gateway,  # type: ignore[arg-type]
        backplane=backplane,
        principal=principal,
        request_id="req-e2e-1",
        source_ip="127.0.0.1",
        retrieval_factory=lambda _s: _FakeRetrieval(),  # type: ignore[arg-type, return-value]
        interactive=True,
        suggestions_enabled=False,
    )

    runtime_task = asyncio.create_task(
        runtime.run(
            stream_id=stream_id,
            session_id=seeded.session_a_id,
            question="Read backend/app/auth/jwt.py",
            model="test-model",
            history=[],
            collection_ids=None,
            client_capabilities=_desktop_caps([LOCAL_FS_READ]),
        )
    )

    # Simulate desktop host subscribing on WS and replying over stateless REST.
    dispatched: dict[str, Any] | None = None
    observed_envelopes: list[dict[str, Any]] = []
    async for env in backplane.subscribe(stream_id):
        observed_envelopes.append(env)
        if env.get("type") == "event" and env.get("name") == "client_tool_request":
            dispatched = env["data"]
            assert dispatched["callId"] == "call-local-read-1"
            assert dispatched["tool"] == LOCAL_FS_READ
            assert dispatched["argsHash"] == hash_args(tool_args)
            assert dispatched["timeoutMs"] == 30_000
            resp = await client.post(
                f"/api/v1/chat/streams/{stream_id}/tool-results/{dispatched['callId']}",
                headers=_auth(token),
                json={
                    "ok": True,
                    "args_hash": dispatched["argsHash"],
                    "result": {"content": _SECRET_SNIPPET},
                    "local_evidence": [
                        {
                            "workspace_root_id": "ws_01",
                            "relative_path": "backend/app/auth/jwt.py",
                            "line_start": 12,
                            "line_end": 20,
                            "content_sha256": hashlib.sha256(_SECRET_SNIPPET.encode()).hexdigest(),
                            "snippet": _SECRET_SNIPPET,
                        }
                    ],
                    "duration_ms": 42,
                    "truncated": False,
                    "execution_meta": {
                        "approval_mode_applied": "auto_approve",
                        "sandbox_mode_applied": "workspace_scoped",
                    },
                },
            )
            assert resp.status_code == 200, resp.text
            assert resp.json() == {"status": "recorded", "call_id": "call-local-read-1"}

    answered = await runtime_task
    assert answered is True
    assert dispatched is not None

    # Verify event:local_citation emitted before done and counted in done.citationCount.
    local_citation_events = [
        e
        for e in observed_envelopes
        if e.get("type") == "event" and e.get("name") == "local_citation"
    ]
    assert len(local_citation_events) == 1
    lc_data = local_citation_events[0]["data"]
    assert lc_data["handle"] == "L1"
    assert lc_data["workspaceRootLabel"] == "lumen-copilot"
    assert lc_data["relativePath"] == "backend/app/auth/jwt.py"
    assert lc_data["lineStart"] == 12
    assert lc_data["lineEnd"] == 20
    assert lc_data["deviceId"] == "device-win-001"

    done_env = next(e for e in observed_envelopes if e.get("type") == "done")
    assert done_env["data"]["citationCount"] == 1

    # Verify ADR-0042: L# local evidence NEVER persisted to source_handles or documents!
    async with sessionmaker() as verify:
        handles_rows = (await verify.execute(select(models.SourceHandle))).scalars().all()
        assert all(not row.handle.startswith("L") for row in handles_rows)
        assert _SECRET_SNIPPET not in str([row.evidence for row in handles_rows])
        docs_rows = (await verify.execute(select(models.Document))).scalars().all()
        assert docs_rows == []

        # Verify INV-6 content-free audit events (local_tool.invoked + local_tool.result).
        events = await AuditEventRepository(verify, seeded.tenant_a).list_recent(limit=50)
        actions = {ev.action for ev in events}
        assert AuditAction.LOCAL_TOOL_INVOKED.value in actions
        assert AuditAction.LOCAL_TOOL_RESULT.value in actions
        for ev in events:
            if ev.action.startswith("local_tool."):
                assert _SECRET_SNIPPET not in str(ev.metadata)
                assert ev.metadata.get("args_hash") == hash_args(tool_args)


# ---------------------------------------------------------------------------
# 3. Live stdout/stderr streaming via POST .../output → event:code_output
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_live_stdout_streaming_relays_code_output_and_preserves_monotonic_seq(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    backplane: InMemoryBackplane,
    seeded: _Seeded,
) -> None:
    """T2 local.exec under default auto_approve streams live stdout/stderr via REST output."""
    stream_id = f"stream-{uuid.uuid4().hex}"
    principal = Principal(
        user_id=seeded.owner_a_id,
        tenant_id=seeded.tenant_a,
        roles=(Role.MEMBER,),
    )
    await backplane.bind_owner(
        stream_id, StreamOwner(owner_id=seeded.owner_a_id, tenant_id=seeded.tenant_a)
    )
    token = await _login(client, seeded.owner_a_email)

    exec_args = {
        "workspace_root_id": "ws_01",
        "argv": ["pytest", "-q"],
        "stream_output": True,
    }
    gateway = _ScriptedGateway(
        turns=[
            [
                StreamEvent(
                    tool_calls=(ToolCall(id="call-exec-1", name=LOCAL_EXEC, arguments=exec_args),),
                    finish_reason="tool_calls",
                )
            ],
            [
                StreamEvent(text="Tests passed locally."),
                StreamEvent(finish_reason="stop"),
            ],
        ]
    )
    runtime = ChatRuntime(
        sessionmaker=sessionmaker,
        gateway=gateway,  # type: ignore[arg-type]
        backplane=backplane,
        principal=principal,
        request_id="req-exec-1",
        source_ip="127.0.0.1",
        retrieval_factory=lambda _s: _FakeRetrieval(),  # type: ignore[arg-type, return-value]
        interactive=True,
        suggestions_enabled=False,
    )

    runtime_task = asyncio.create_task(
        runtime.run(
            stream_id=stream_id,
            session_id=seeded.session_a_id,
            question="Run pytest",
            model="test-model",
            history=[],
            collection_ids=None,
            client_capabilities=_desktop_caps([LOCAL_EXEC]),
        )
    )

    observed: list[dict[str, Any]] = []
    run_id_seen: str | None = None
    async for env in backplane.subscribe(stream_id):
        observed.append(env)
        if env.get("type") == "event" and env.get("name") == "client_tool_request":
            data = env["data"]
            run_id_seen = data["runId"]
            # Stream two live chunks (stdout + stderr).
            out1 = await client.post(
                f"/api/v1/chat/streams/{stream_id}/tool-results/{data['callId']}/output",
                headers=_auth(token),
                json={"seq": 0, "stream": "stdout", "text": "collecting tests...\n"},
            )
            assert out1.status_code == 204
            out2 = await client.post(
                f"/api/v1/chat/streams/{stream_id}/tool-results/{data['callId']}/output",
                headers=_auth(token),
                json={"seq": 1, "stream": "stderr", "text": "1 warning\n"},
            )
            assert out2.status_code == 204
            # Settle final result.
            res = await client.post(
                f"/api/v1/chat/streams/{stream_id}/tool-results/{data['callId']}",
                headers=_auth(token),
                json={
                    "ok": True,
                    "args_hash": data["argsHash"],
                    "result": {"stdout": "5 passed", "exit_code": 0},
                    "duration_ms": 210,
                    "execution_meta": {
                        "approval_mode_applied": "auto_approve",
                        "sandbox_mode_applied": "workspace_scoped",
                        "exit_code": 0,
                    },
                },
            )
            assert res.status_code == 200

    assert await runtime_task is True
    assert run_id_seen is not None

    code_outputs = [
        e for e in observed if e.get("type") == "event" and e.get("name") == "code_output"
    ]
    assert len(code_outputs) == 2
    assert code_outputs[0]["data"] == {
        "runId": run_id_seen,
        "callId": "call-exec-1",
        "stream": "stdout",
        "text": "collecting tests...\n",
    }
    assert code_outputs[1]["data"] == {
        "runId": run_id_seen,
        "callId": "call-exec-1",
        "stream": "stderr",
        "text": "1 warning\n",
    }
    # Strictly monotonic seq across the whole stream including REST-relayed code_output!
    seqs = [e["seq"] for e in observed]
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs))


# ---------------------------------------------------------------------------
# 4. Negative tests (AC-N / INV-1..INV-8)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_headless_run_excludes_all_client_tools_and_refuses_direct_call(
    sessionmaker: async_sessionmaker[AsyncSession],
    backplane: InMemoryBackplane,
    seeded: _Seeded,
) -> None:
    """Headless Celery runs (interactive=False) NEVER offer or execute client tools."""
    stream_id = f"stream-headless-{uuid.uuid4().hex}"
    principal = Principal(
        user_id=seeded.owner_a_id,
        tenant_id=seeded.tenant_a,
        roles=(Role.MEMBER,),
    )
    gateway = _ScriptedGateway(
        turns=[
            [
                StreamEvent(
                    tool_calls=(
                        ToolCall(
                            id="call-headless-local",
                            name=LOCAL_FS_READ,
                            arguments={"workspace_root_id": "ws_01", "relative_path": "README.md"},
                        ),
                    ),
                    finish_reason="tool_calls",
                )
            ],
            [
                StreamEvent(text="Cannot access local files in a headless run."),
                StreamEvent(finish_reason="stop"),
            ],
        ]
    )
    runtime = ChatRuntime(
        sessionmaker=sessionmaker,
        gateway=gateway,  # type: ignore[arg-type]
        backplane=backplane,
        principal=principal,
        request_id="req-headless",
        source_ip="127.0.0.1",
        retrieval_factory=lambda _s: _FakeRetrieval(),  # type: ignore[arg-type, return-value]
        interactive=False,
        suggestions_enabled=False,
    )
    assistant_cfg = AssistantRunConfig(
        system_prompt=GROUNDED_SYSTEM_PROMPT,
        allowed=frozenset({"search_passages", LOCAL_FS_READ, LOCAL_EXEC}),
        collection_ids=None,
        model=None,
    )
    answered = await runtime.run(
        stream_id=stream_id,
        session_id=seeded.session_a_id,
        question="Read local README",
        model="test-model",
        history=[],
        collection_ids=None,
        assistant_config=assistant_cfg,
        client_capabilities=_desktop_caps([LOCAL_FS_READ, LOCAL_EXEC]),
    )
    assert answered is True
    # Zero client tools offered to the model.
    assert LOCAL_TOOL_NAMES.isdisjoint(set(gateway.calls[0]["tool_names"]))
    # Direct invocation was refused as tool_not_permitted, zero client_tool_request emitted.
    replay = [env async for env in backplane.subscribe(stream_id)]
    assert not any(
        e.get("type") == "event" and e.get("name") == "client_tool_request" for e in replay
    )
    tool_results = [
        e for e in replay if e.get("type") == "event" and e.get("name") == "tool_result"
    ]
    assert len(tool_results) == 1
    assert tool_results[0]["data"]["ok"] is False
    assert tool_results[0]["data"]["error"] == ERROR_NOT_PERMITTED


@pytest.mark.parametrize("lane", ["corpus", "web", "sql"])
@pytest.mark.asyncio
async def test_single_lane_subagents_exclude_all_client_tools(
    lane: SingleLaneKind,
    sessionmaker: async_sessionmaker[AsyncSession],
    backplane: InMemoryBackplane,
    seeded: _Seeded,
) -> None:
    """Single-lane subagents (corpus/web/sql) NEVER receive client tools even if interactive."""
    assert (
        filter_client_tool_names(
            interactive=True,
            capabilities=_desktop_caps(list(LOCAL_TOOL_NAMES)),
            lane=lane,
        )
        == frozenset()
    )
    stream_id = f"stream-lane-{lane}-{uuid.uuid4().hex}"
    principal = Principal(
        user_id=seeded.owner_a_id,
        tenant_id=seeded.tenant_a,
        roles=(Role.MEMBER,),
    )
    gateway = _ScriptedGateway(
        turns=[
            [
                StreamEvent(
                    tool_calls=(
                        ToolCall(
                            id=f"call-lane-{lane}",
                            name=LOCAL_FS_LIST,
                            arguments={"workspace_root_id": "ws_01"},
                        ),
                    ),
                    finish_reason="tool_calls",
                )
            ],
            [StreamEvent(text="Done."), StreamEvent(finish_reason="stop")],
        ]
    )
    runtime = ChatRuntime(
        sessionmaker=sessionmaker,
        gateway=gateway,  # type: ignore[arg-type]
        backplane=backplane,
        principal=principal,
        request_id=f"req-lane-{lane}",
        source_ip="127.0.0.1",
        retrieval_factory=lambda _s: _FakeRetrieval(),  # type: ignore[arg-type, return-value]
        interactive=True,
        suggestions_enabled=False,
    )
    await runtime.run(
        stream_id=stream_id,
        session_id=seeded.session_a_id,
        question="Subagent task",
        model="test-model",
        history=[],
        collection_ids=None,
        client_capabilities=_desktop_caps(list(LOCAL_TOOL_NAMES)),
        lane=lane,
    )
    assert LOCAL_TOOL_NAMES.isdisjoint(set(gateway.calls[0]["tool_names"]))
    replay = [env async for env in backplane.subscribe(stream_id)]
    tool_results = [
        e for e in replay if e.get("type") == "event" and e.get("name") == "tool_result"
    ]
    assert tool_results[0]["data"]["ok"] is False
    assert tool_results[0]["data"]["error"] == ERROR_NOT_PERMITTED


@pytest.mark.asyncio
async def test_unadvertised_local_tool_is_refused_as_tool_not_permitted(
    sessionmaker: async_sessionmaker[AsyncSession],
    backplane: InMemoryBackplane,
    seeded: _Seeded,
) -> None:
    """Invoking a local tool not in client_capabilities.advertised_tools → tool_not_permitted."""
    stream_id = f"stream-unadv-{uuid.uuid4().hex}"
    principal = Principal(
        user_id=seeded.owner_a_id,
        tenant_id=seeded.tenant_a,
        roles=(Role.MEMBER,),
    )
    gateway = _ScriptedGateway(
        turns=[
            [
                StreamEvent(
                    tool_calls=(
                        ToolCall(
                            id="call-unadvertised-exec",
                            name=LOCAL_EXEC,
                            arguments={"workspace_root_id": "ws_01", "argv": ["ls"]},
                        ),
                    ),
                    finish_reason="tool_calls",
                )
            ],
            [StreamEvent(text="Local exec is unavailable."), StreamEvent(finish_reason="stop")],
        ]
    )
    runtime = ChatRuntime(
        sessionmaker=sessionmaker,
        gateway=gateway,  # type: ignore[arg-type]
        backplane=backplane,
        principal=principal,
        request_id="req-unadv",
        source_ip="127.0.0.1",
        retrieval_factory=lambda _s: _FakeRetrieval(),  # type: ignore[arg-type, return-value]
        interactive=True,
        suggestions_enabled=False,
    )
    # Desktop only advertises local.fs.list, NOT local.exec.
    await runtime.run(
        stream_id=stream_id,
        session_id=seeded.session_a_id,
        question="Run ls",
        model="test-model",
        history=[],
        collection_ids=None,
        client_capabilities=_desktop_caps([LOCAL_FS_LIST]),
    )
    assert LOCAL_FS_LIST in gateway.calls[0]["tool_names"]
    assert LOCAL_EXEC not in gateway.calls[0]["tool_names"]
    replay = [env async for env in backplane.subscribe(stream_id)]
    assert not any(
        e.get("type") == "event" and e.get("name") == "client_tool_request" for e in replay
    )
    tool_results = [
        e for e in replay if e.get("type") == "event" and e.get("name") == "tool_result"
    ]
    assert tool_results[0]["data"]["ok"] is False
    assert tool_results[0]["data"]["error"] == ERROR_NOT_PERMITTED


@pytest.mark.asyncio
async def test_cross_tenant_and_non_owner_callbacks_return_opaque_404_with_denial_audit(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    backplane: InMemoryBackplane,
    seeded: _Seeded,
) -> None:
    """INV-1/INV-2: Foreign tenant & same-tenant non-owner POSTs return opaque 404 + audit."""
    stream_id = f"stream-own-{uuid.uuid4().hex}"
    call_id = "call-owned-1"
    args_hash = hash_args({"workspace_root_id": "ws_01"})
    await backplane.bind_owner(
        stream_id, StreamOwner(owner_id=seeded.owner_a_id, tenant_id=seeded.tenant_a)
    )
    await backplane.register_client_tool_pending(
        PendingClientToolCall(
            stream_id=stream_id,
            call_id=call_id,
            run_id=str(uuid.uuid4()),
            owner_id=seeded.owner_a_id,
            tenant_id=seeded.tenant_a,
            tool_name=LOCAL_FS_LIST,
            args_hash=args_hash,
            device_id="device-win-001",
            workspace_root_id="ws_01",
            approval_mode_effective="auto_approve",
            sandbox_mode_effective="workspace_scoped",
            deadline_epoch_ms=9_999_999_999_999,
            state="running",
        )
    )

    other_a_token = await _login(client, seeded.other_a_email)
    user_b_token = await _login(client, seeded.user_b_email)
    body = {"ok": True, "args_hash": args_hash, "result": {"entries": []}}
    out_body = {"seq": 0, "stream": "stdout", "text": "forged"}

    for token in (other_a_token, user_b_token):
        r1 = await client.post(
            f"/api/v1/chat/streams/{stream_id}/tool-results/{call_id}",
            headers=_auth(token),
            json=body,
        )
        assert r1.status_code == 404, r1.text
        r2 = await client.post(
            f"/api/v1/chat/streams/{stream_id}/tool-results/{call_id}/output",
            headers=_auth(token),
            json=out_body,
        )
        assert r2.status_code == 404, r2.text

    # Pending call must remain untouched and unsettled.
    assert await backplane.get_client_tool_result(stream_id, call_id) is None

    # Durable permission.denied audit events recorded for the non-owner attempts.
    async with sessionmaker() as verify:
        events_a = await AuditEventRepository(verify, seeded.tenant_a).list_recent(limit=20)
        events_b = await AuditEventRepository(verify, seeded.tenant_b).list_recent(limit=20)
        assert any(e.action == AuditAction.PERMISSION_DENIED.value for e in events_a)
        assert any(e.action == AuditAction.PERMISSION_DENIED.value for e in events_b)


@pytest.mark.asyncio
async def test_mismatched_args_hash_duplicate_call_id_and_sandbox_downgrade_return_409(
    client: AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    backplane: InMemoryBackplane,
    seeded: _Seeded,
) -> None:
    """args_hash mismatch, sandbox downgrade, and duplicate call_id all fail closed with 409."""
    stream_id = f"stream-409-{uuid.uuid4().hex}"
    call_id = "call-409-1"
    expected_hash = hash_args({"workspace_root_id": "ws_01", "argv": ["pytest"]})
    await backplane.bind_owner(
        stream_id, StreamOwner(owner_id=seeded.owner_a_id, tenant_id=seeded.tenant_a)
    )
    await backplane.register_client_tool_pending(
        PendingClientToolCall(
            stream_id=stream_id,
            call_id=call_id,
            run_id=str(uuid.uuid4()),
            owner_id=seeded.owner_a_id,
            tenant_id=seeded.tenant_a,
            tool_name=LOCAL_EXEC,
            args_hash=expected_hash,
            device_id="device-win-001",
            workspace_root_id="ws_01",
            approval_mode_effective="auto_approve",
            sandbox_mode_effective="os_sandboxed",
            deadline_epoch_ms=9_999_999_999_999,
            state="running",
        )
    )
    owner_token = await _login(client, seeded.owner_a_email)

    # 1. Mismatched args_hash → 409 Conflict + local_tool.denied audit.
    wrong_hash = "0" * 64
    r_mismatch = await client.post(
        f"/api/v1/chat/streams/{stream_id}/tool-results/{call_id}",
        headers=_auth(owner_token),
        json={"ok": True, "args_hash": wrong_hash, "result": {}},
    )
    assert r_mismatch.status_code == 409, r_mismatch.text
    assert r_mismatch.json()["code"] == "args_hash_mismatch"

    # 2. Sandbox downgrade claim (workspace_scoped < os_sandboxed) → 409 Conflict.
    r_downgrade = await client.post(
        f"/api/v1/chat/streams/{stream_id}/tool-results/{call_id}",
        headers=_auth(owner_token),
        json={
            "ok": True,
            "args_hash": expected_hash,
            "result": {},
            "execution_meta": {
                "approval_mode_applied": "auto_approve",
                "sandbox_mode_applied": "workspace_scoped",
            },
        },
    )
    assert r_downgrade.status_code == 409, r_downgrade.text
    assert r_downgrade.json()["code"] == "sandbox_mode_downgrade"

    # 3. Valid settlement succeeds once (200).
    valid_body = {
        "ok": True,
        "args_hash": expected_hash,
        "result": {"exit_code": 0},
        "execution_meta": {
            "approval_mode_applied": "auto_approve",
            "sandbox_mode_applied": "os_sandboxed",
            "exit_code": 0,
        },
    }
    r_ok = await client.post(
        f"/api/v1/chat/streams/{stream_id}/tool-results/{call_id}",
        headers=_auth(owner_token),
        json=valid_body,
    )
    assert r_ok.status_code == 200, r_ok.text

    # 4. Duplicate submission for same call_id (single-use correlation) → 409 Conflict.
    r_dup = await client.post(
        f"/api/v1/chat/streams/{stream_id}/tool-results/{call_id}",
        headers=_auth(owner_token),
        json=valid_body,
    )
    assert r_dup.status_code == 409, r_dup.text
    assert r_dup.json()["code"] == "client_tool_already_settled"

    # 5. Late output chunk after settlement → 409 Conflict.
    r_late_out = await client.post(
        f"/api/v1/chat/streams/{stream_id}/tool-results/{call_id}/output",
        headers=_auth(owner_token),
        json={"seq": 0, "stream": "stdout", "text": "late"},
    )
    assert r_late_out.status_code == 409, r_late_out.text

    # Verify local_tool.denied audit events were emitted for hash mismatch & downgrade.
    async with sessionmaker() as verify:
        events = await AuditEventRepository(verify, seeded.tenant_a).list_recent(limit=30)
        denied = [e for e in events if e.action == AuditAction.LOCAL_TOOL_DENIED.value]
        reasons = {e.metadata.get("reason") for e in denied}
        assert {"args_hash_mismatch", "sandbox_mode_downgrade"} <= reasons


@pytest.mark.asyncio
async def test_stop_cancellation_emits_client_tool_cancel_and_resolves_cleanly(
    sessionmaker: async_sessionmaker[AsyncSession],
    backplane: InMemoryBackplane,
    seeded: _Seeded,
) -> None:
    """Stop (backplane.signal_cancel) emits event:client_tool_cancel and aborts cleanly."""
    stream_id = f"stream-stop-{uuid.uuid4().hex}"
    principal = Principal(
        user_id=seeded.owner_a_id,
        tenant_id=seeded.tenant_a,
        roles=(Role.MEMBER,),
    )
    caps = _desktop_caps([LOCAL_EXEC])
    seq_counter = 0

    async def _next_seq() -> int:
        nonlocal seq_counter
        val = seq_counter
        seq_counter += 1
        return val

    async with sessionmaker() as session:
        audit = AuditSink(AuditEventRepository(session, seeded.tenant_a))
        bridge = ClientToolBridge(
            backplane=backplane,
            stream_id=stream_id,
            principal=principal,
            capabilities=caps,
            audit=audit,
            actor=AuditActor.user(seeded.owner_a_id),
            request_id="req-stop-1",
            source_ip="127.0.0.1",
            next_seq=_next_seq,
            session_id=seeded.session_a_id,
        )
        client_tools = bridge.build_tools()
        runner = ToolRunner(
            allowed=frozenset(client_tools),
            invocations=ToolInvocationRepository(session, seeded.tenant_a),
            audit=audit,
            actor=AuditActor.user(seeded.owner_a_id),
            request_id="req-stop-1",
            source_ip="127.0.0.1",
            session_id=seeded.session_a_id,
            gate=ClientAwareApprovalGate(
                inner=DenyAllApprovalGate(),
                session=session,
                tenant_id=seeded.tenant_a,
                capabilities=caps,
            ),
            extra_tools=client_tools,
        )
        ctx = ToolContext(principal=principal, retrieval=_FakeRetrieval())  # type: ignore[arg-type]
        run_task = asyncio.create_task(
            runner.run(
                call=ToolCall(
                    id="call-stop-exec",
                    name=LOCAL_EXEC,
                    arguments={"workspace_root_id": "ws_01", "argv": ["sleep", "60"]},
                ),
                context=ctx,
            )
        )

        # Wait until event:client_tool_request is published, then fire Stop!
        sub = backplane.subscribe(stream_id)
        try:
            first_env = await asyncio.wait_for(anext(sub), timeout=3.0)
            assert first_env["type"] == "event"
            assert first_env["name"] == "client_tool_request"
            assert first_env["data"]["callId"] == "call-stop-exec"

            await backplane.signal_cancel(stream_id)

            cancel_env = await asyncio.wait_for(anext(sub), timeout=3.0)
            assert cancel_env["type"] == "event"
            assert cancel_env["name"] == "client_tool_cancel"
            assert cancel_env["data"] == {
                "callId": "call-stop-exec",
                "reason": "user_cancelled",
            }
        finally:
            await sub.aclose()

        result = await asyncio.wait_for(run_task, timeout=3.0)
        assert result.ok is False
        assert result.error == ERROR_TOOL_CANCELLED
        await session.commit()

    # Pending call marked cancelled & durable local_tool.cancelled audited.
    pending = await backplane.get_client_tool_pending(stream_id, "call-stop-exec")
    assert pending is not None and pending.state == "cancelled"
    async with sessionmaker() as verify:
        events = await AuditEventRepository(verify, seeded.tenant_a).list_recent(limit=20)
        cancelled = [e for e in events if e.action == AuditAction.LOCAL_TOOL_CANCELLED.value]
        assert len(cancelled) == 1
        assert cancelled[0].metadata["call_id"] == "call-stop-exec"
        assert cancelled[0].metadata["reason"] == "user_cancelled"


@pytest.mark.asyncio
async def test_fabricated_local_handle_triggers_no_sources_fallback(
    sessionmaker: async_sessionmaker[AsyncSession],
    backplane: InMemoryBackplane,
    seeded: _Seeded,
) -> None:
    """ADR-0045 N-11: Fabricating [L99] without server-minted local evidence triggers fallback."""
    stream_id = f"stream-fab-{uuid.uuid4().hex}"
    principal = Principal(
        user_id=seeded.owner_a_id,
        tenant_id=seeded.tenant_a,
        roles=(Role.MEMBER,),
    )
    gateway = _ScriptedGateway(
        turns=[
            [
                StreamEvent(text="According to local file [L99], the key is 1234."),
                StreamEvent(finish_reason="stop"),
            ]
        ]
    )
    runtime = ChatRuntime(
        sessionmaker=sessionmaker,
        gateway=gateway,  # type: ignore[arg-type]
        backplane=backplane,
        principal=principal,
        request_id="req-fab",
        source_ip="127.0.0.1",
        retrieval_factory=lambda _s: _FakeRetrieval(),  # type: ignore[arg-type, return-value]
        interactive=True,
        suggestions_enabled=False,
    )
    await runtime.run(
        stream_id=stream_id,
        session_id=seeded.session_a_id,
        question="What is the key?",
        model="test-model",
        history=[],
        collection_ids=None,
        client_capabilities=_desktop_caps([LOCAL_FS_READ]),
    )
    replay = [env async for env in backplane.subscribe(stream_id)]
    text = "".join(e["data"]["text"] for e in replay if e.get("type") == "delta")
    assert text == NO_SOURCES_FALLBACK
    assert not any(e.get("type") == "event" and e.get("name") == "local_citation" for e in replay)


@pytest.mark.asyncio
async def test_tenant_disabled_local_tool_is_excluded_from_interactive_turn(
    sessionmaker: async_sessionmaker[AsyncSession],
    backplane: InMemoryBackplane,
    seeded: _Seeded,
) -> None:
    """Tenant admin policy enabled=False excludes a client tool even when desktop advertises it."""
    async with sessionmaker() as session:
        await TenantToolPolicyRepository(session, seeded.tenant_a).upsert(
            tool_name=LOCAL_EXEC,
            enabled=False,
            requires_approval=True,
            updated_by=seeded.owner_a_id,
        )
        await session.commit()

    stream_id = f"stream-policy-{uuid.uuid4().hex}"
    principal = Principal(
        user_id=seeded.owner_a_id,
        tenant_id=seeded.tenant_a,
        roles=(Role.MEMBER,),
    )
    gateway = _ScriptedGateway(
        turns=[[StreamEvent(text="Done."), StreamEvent(finish_reason="stop")]]
    )
    runtime = ChatRuntime(
        sessionmaker=sessionmaker,
        gateway=gateway,  # type: ignore[arg-type]
        backplane=backplane,
        principal=principal,
        request_id="req-policy",
        source_ip="127.0.0.1",
        retrieval_factory=lambda _s: _FakeRetrieval(),  # type: ignore[arg-type, return-value]
        interactive=True,
        suggestions_enabled=False,
    )
    await runtime.run(
        stream_id=stream_id,
        session_id=seeded.session_a_id,
        question="Check workspace",
        model="test-model",
        history=[],
        collection_ids=None,
        client_capabilities=_desktop_caps([LOCAL_FS_LIST, LOCAL_EXEC]),
    )
    offered = set(gateway.calls[0]["tool_names"])
    assert LOCAL_FS_LIST in offered
    assert LOCAL_EXEC not in offered


@pytest.mark.asyncio
async def test_send_message_rejects_raw_os_path_in_client_capabilities(
    client: AsyncClient,
    seeded: _Seeded,
) -> None:
    """Privacy guard (ADR-0045 §4.3): raw workstation OS paths in labels fail with 422."""
    token = await _login(client, seeded.owner_a_email)
    resp = await client.post(
        f"/api/v1/chat/sessions/{seeded.session_a_id}/messages",
        headers=_auth(token),
        json={
            "content": "List files",
            "client_capabilities": {
                "device_id": "device-win-001",
                "platform": "windows",
                "advertised_tools": [LOCAL_FS_LIST],
                "mounted_workspace_labels": [r"C:\Users\alice\secret-repo"],
                "local_approval_mode": "auto_approve",
                "local_sandbox_mode": "workspace_scoped",
            },
        },
    )
    assert resp.status_code == 422, resp.text
