"""Configurable approval posture (auto_approve default) & unified HITL engine (ADR-0044, #501).

Covers:
- Domain ``ApprovalMode`` narrowing-only lattice & default ``auto_approve`` posture.
- Correlated backplane request/reply (``InMemoryBackplane`` + mocked ``RedisBackplane``),
  including ``_CANCEL_PREFIX`` wakeup and pre-delivered durable replies.
- ``InteractiveApprovalGate`` + ``ToolRunner`` under ``auto_approve``, ``confirm_writes``,
  and ``confirm_all`` (WS envelopes validated against
  ``contracts/websocket-envelopes.schema.json``).
- Stateless REST endpoint ``POST /api/v1/chat/streams/{stream_id}/approvals/{approval_id}``.
- Admin ``/admin/settings``, User ``/preferences``, and ``SendMessageRequest`` narrowing lattice.
- Full ADR-0044 §9 negative-test matrix (N1–N15): tampered ``args_hash``, tampered
  ``ApprovalRecord``, cross-tenant & same-tenant non-owner 404 + durable ``permission.denied``,
  missing JWT 401, expired & reused 409 + single-use ``consumed_at``, headless fail-closed,
  Stop cancellation, audit-sink failure under ``auto_approve``, ``enabled=false`` kill-switch
  under ``auto_approve``, ``suggest``/``draft`` autonomy under ``auto_approve``, T3
  non-auto-approve, and Redis outage DB-reconciliation resilience.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import (
    current_user,
    get_backplane_dep,
    get_db_session,
    get_durable_audit_transactions_dep,
    get_settings_dep,
)
from app.auth.principal import Principal
from app.core.config import get_settings
from app.db.repositories import (
    ActionApprovalRepository,
    AuditEventRepository,
    ChatSessionRepository,
    TenantRepository,
    TenantToolPolicyRepository,
    ToolInvocationRepository,
    UserRepository,
)
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AutonomyLevel, Role
from app.domain.llm import ToolCall
from app.domain.tools import (
    APPROVAL_REASON_ALREADY_DECIDED,
    APPROVAL_REASON_ARGS_MISMATCH,
    APPROVAL_REASON_CANCELLED,
    APPROVAL_REASON_EXPIRED,
    APPROVAL_REASON_HEADLESS_UNAVAILABLE,
    APPROVAL_REASON_POLICY_DISABLED,
    APPROVAL_REASON_RECORD_INVALID,
    APPROVAL_REASON_USER_DENIED,
    APPROVAL_SCOPE_POLICY_AUTO_APPROVE,
    APPROVAL_SCOPE_TENANT_PREAPPROVAL,
    APPROVAL_SCOPE_USER_INTERACTIVE,
    ERROR_APPROVAL_DENIED,
    ERROR_AUTONOMY_DENIED,
    ActionApprovalStatus,
    ApprovalMode,
    RiskTier,
    ToolHandlerResult,
    is_less_restrictive,
    narrow_approval_mode,
    validate_approval_mode_narrowing,
)
from app.main import create_app
from app.realtime.backplane import InMemoryBackplane, RedisBackplane, StreamOwner
from app.services.audit import AuditSink
from app.services.tools.gate import InteractiveApprovalGate
from app.services.tools.runner import ToolRunner, hash_args
from app.services.tools.types import (
    ApprovalDecision,
    ApprovalRecord,
    ApprovalRequest,
    ToolContext,
    ToolDefinition,
)
from tests._audit_helpers import RecordingDurableAuditTransactions
from tests._db_helpers import copy_sqlite_schema

import app.db.models  # noqa: F401  isort: skip — register ORM metadata


class _FakeRetrieval:
    """Unused retrieval stand-in for offline tool governance tests."""


class _World:
    def __init__(
        self,
        *,
        sessionmaker: async_sessionmaker[AsyncSession],
        tenant_a: uuid.UUID,
        tenant_b: uuid.UUID,
        alice: Principal,
        bob: Principal,
        charlie: Principal,
        chat_id: uuid.UUID,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b
        self.alice = alice
        self.bob = bob
        self.charlie = charlie
        self.chat_id = chat_id


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[_World]:
    # File-backed SQLite provides genuinely independent transactions for
    # durable pre-dispatch audit + cross-session approval reconciliation.
    url = f"sqlite+aiosqlite:///{(tmp_path / 'hitl.db').as_posix()}"
    engine = create_async_engine(url, connect_args={"timeout": 30})

    @event.listens_for(engine.sync_engine, "connect")
    def _set_busy_timeout(dbapi_conn: Any, _record: object) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()

    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
            await conn.execute(text("PRAGMA journal_mode=WAL"))
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as seed:
            tenant_a = await TenantRepository(seed).create(name="Acme")
            tenant_b = await TenantRepository(seed).create(name="Globex")
            alice_row = await UserRepository(seed, tenant_a.id).create(
                email="alice@acme.test", password_hash="x", roles=[Role.ADMIN]
            )
            bob_row = await UserRepository(seed, tenant_a.id).create(
                email="bob@acme.test", password_hash="x", roles=[Role.MEMBER]
            )
            charlie_row = await UserRepository(seed, tenant_b.id).create(
                email="charlie@globex.test", password_hash="x", roles=[Role.ADMIN]
            )
            chat = await ChatSessionRepository(seed, tenant_a.id).create(
                owner_id=alice_row.id, model="openrouter/anthropic/claude-haiku-4.5", title="t"
            )
            await seed.commit()
            yield _World(
                sessionmaker=factory,
                tenant_a=tenant_a.id,
                tenant_b=tenant_b.id,
                alice=Principal(user_id=alice_row.id, tenant_id=tenant_a.id, roles=(Role.ADMIN,)),
                bob=Principal(user_id=bob_row.id, tenant_id=tenant_a.id, roles=(Role.MEMBER,)),
                charlie=Principal(
                    user_id=charlie_row.id, tenant_id=tenant_b.id, roles=(Role.ADMIN,)
                ),
                chat_id=chat.id,
            )
    finally:
        await engine.dispose()


def _ws_schema() -> dict[str, Any]:
    root = Path(__file__).resolve().parent.parent.parent
    return json.loads((root / "contracts" / "websocket-envelopes.schema.json").read_text())


def _t2_tool(calls: list[dict[str, Any]], *, name: str = "run_python") -> ToolDefinition:
    async def _handler(args: dict[str, Any], ctx: ToolContext) -> ToolHandlerResult:
        del ctx
        calls.append(dict(args))
        return ToolHandlerResult(content="executed ok", summary="ok")

    return ToolDefinition(
        name=name,
        description="Execute python code",
        json_schema={
            "type": "object",
            "properties": {
                "code": {"type": "string"},
                "api_token": {"type": "string"},
            },
            "required": ["code"],
            "additionalProperties": False,
        },
        handler=_handler,
        risk_tier=RiskTier.T2,
        requires_approval=True,
        read_only=False,
    )


def _t1_tool(calls: list[dict[str, Any]], *, name: str = "write_file") -> ToolDefinition:
    async def _handler(args: dict[str, Any], ctx: ToolContext) -> ToolHandlerResult:
        del ctx
        calls.append(dict(args))
        return ToolHandlerResult(content="wrote file", summary="ok")

    return ToolDefinition(
        name=name,
        description="Write file artifact",
        json_schema={
            "type": "object",
            "properties": {"filename": {"type": "string"}, "content": {"type": "string"}},
            "required": ["filename", "content"],
            "additionalProperties": False,
        },
        handler=_handler,
        risk_tier=RiskTier.T1,
        requires_approval=False,
        read_only=False,
    )


def _t3_tool(calls: list[dict[str, Any]]) -> ToolDefinition:
    async def _handler(args: dict[str, Any], ctx: ToolContext) -> ToolHandlerResult:
        del ctx
        calls.append(dict(args))
        return ToolHandlerResult(content="deleted", summary="ok")

    return ToolDefinition(
        name="bulk_delete_external",
        description="Destructive T3 action",
        json_schema={
            "type": "object",
            "properties": {"target": {"type": "string"}},
            "required": ["target"],
            "additionalProperties": False,
        },
        handler=_handler,
        risk_tier=RiskTier.T3,
        requires_approval=True,
        read_only=False,
    )


def _make_test_app(
    world: _World,
    *,
    backplane: InMemoryBackplane,
    principal: Principal | None,
    approval_mode: ApprovalMode = ApprovalMode.AUTO_APPROVE,
) -> tuple[Any, RecordingDurableAuditTransactions]:
    app = create_app()
    durable = RecordingDurableAuditTransactions()
    settings = get_settings().model_copy(update={"approval_mode": approval_mode})

    async def _session_dep() -> AsyncIterator[AsyncSession]:
        async with world.sessionmaker() as session:
            yield session

    app.dependency_overrides[get_db_session] = _session_dep
    app.dependency_overrides[get_backplane_dep] = lambda: backplane
    app.dependency_overrides[get_settings_dep] = lambda: settings
    app.dependency_overrides[get_durable_audit_transactions_dep] = lambda: durable
    if principal is not None:
        app.dependency_overrides[current_user] = lambda: principal
    return app, durable


# ---------------------------------------------------------------------------
# 1. Domain ApprovalMode narrowing lattice & default settings
# ---------------------------------------------------------------------------


def test_settings_default_approval_mode_is_auto_approve() -> None:
    settings = get_settings()
    assert settings.approval_mode is ApprovalMode.AUTO_APPROVE
    assert settings.approval_interactive_ttl_seconds == 300


def test_approval_mode_narrowing_lattice() -> None:
    assert ApprovalMode.AUTO_APPROVE.rank == 0
    assert ApprovalMode.CONFIRM_WRITES.rank == 1
    assert ApprovalMode.CONFIRM_ALL.rank == 2

    assert narrow_approval_mode(None, None) is ApprovalMode.AUTO_APPROVE
    assert (
        narrow_approval_mode(ApprovalMode.AUTO_APPROVE, ApprovalMode.CONFIRM_WRITES)
        is ApprovalMode.CONFIRM_WRITES
    )
    assert (
        narrow_approval_mode(ApprovalMode.CONFIRM_ALL, ApprovalMode.AUTO_APPROVE)
        is ApprovalMode.CONFIRM_ALL
    )
    assert is_less_restrictive(ApprovalMode.AUTO_APPROVE, ApprovalMode.CONFIRM_WRITES) is True
    assert is_less_restrictive(ApprovalMode.CONFIRM_ALL, ApprovalMode.CONFIRM_WRITES) is False

    assert (
        validate_approval_mode_narrowing(None, floor=ApprovalMode.CONFIRM_WRITES)
        is ApprovalMode.CONFIRM_WRITES
    )
    assert (
        validate_approval_mode_narrowing(
            ApprovalMode.CONFIRM_ALL, floor=ApprovalMode.CONFIRM_WRITES
        )
        is ApprovalMode.CONFIRM_ALL
    )
    with pytest.raises(ValueError, match="less restrictive"):
        validate_approval_mode_narrowing(
            ApprovalMode.AUTO_APPROVE, floor=ApprovalMode.CONFIRM_WRITES
        )


# ---------------------------------------------------------------------------
# 2. Backplane correlated request/reply (InMemory + mocked Redis)
# ---------------------------------------------------------------------------


async def test_inmemory_backplane_correlated_reply_and_cancel() -> None:
    bp = InMemoryBackplane()

    # Pre-delivered durable reply returns immediately.
    await bp.publish_reply("corr-early", {"status": "approved"})
    assert await bp.get_reply("corr-early") == {"status": "approved"}
    assert await bp.await_reply("corr-early", timeout_seconds=1.0, stream_id="s1") == {
        "status": "approved"
    }

    # Live reply wakes awaiting coroutine.
    armed = asyncio.Event()
    waiter = asyncio.create_task(
        bp.await_reply("corr-live", timeout_seconds=2.0, stream_id="s2", armed=armed)
    )
    await armed.wait()
    await bp.publish_reply("corr-live", {"status": "denied"})
    assert await waiter == {"status": "denied"}

    # Timeout returns None.
    assert await bp.await_reply("corr-timeout", timeout_seconds=0.05, stream_id="s3") is None

    # _CANCEL_PREFIX cancellation wakes await_reply with CancelledError.
    armed_cancel = asyncio.Event()
    cancel_waiter = asyncio.create_task(
        bp.await_reply("corr-cancel", timeout_seconds=5.0, stream_id="s4", armed=armed_cancel)
    )
    await armed_cancel.wait()
    await bp.signal_cancel("s4")
    with pytest.raises(asyncio.CancelledError):
        await cancel_waiter


async def test_redis_backplane_correlated_reply_respects_cancel_channel() -> None:
    """Verify RedisBackplane MULTI/EXEC publish_reply & cancel wakeup without live Redis."""
    stored: dict[str, str] = {}
    queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}

    class _FakePipe:
        def __init__(self) -> None:
            self.ops: list[tuple[str, Any]] = []

        async def __aenter__(self) -> _FakePipe:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        def set(self, key: str, value: str, *, ex: int) -> None:
            self.ops.append(("set", (key, value, ex)))

        def publish(self, channel: str, value: str) -> None:
            self.ops.append(("publish", (channel, value)))

        async def execute(self) -> list[Any]:
            for op, args in self.ops:
                if op == "set":
                    stored[args[0]] = args[1]
                elif op == "publish":
                    q = queues.get(args[0])
                    if q is not None:
                        q.put_nowait({"type": "message", "channel": args[0], "data": args[1]})
            return [True] * len(self.ops)

    class _FakePubSub:
        def __init__(self) -> None:
            self.q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            self.channels: list[str] = []

        async def subscribe(self, *channels: str) -> None:
            for ch in channels:
                self.channels.append(ch)
                queues[ch] = self.q
                self.q.put_nowait({"type": "subscribe", "channel": ch, "data": 1})

        async def unsubscribe(self, *channels: str) -> None:
            for ch in channels:
                queues.pop(ch, None)

        async def get_message(self, *, timeout: float = 0.0) -> dict[str, Any] | None:  # noqa: ASYNC109
            try:
                return await asyncio.wait_for(self.q.get(), timeout=timeout)
            except TimeoutError:
                return None

        async def aclose(self) -> None:
            return None

    class _FakeClient:
        def pipeline(self, *, transaction: bool = True) -> _FakePipe:
            assert transaction is True
            return _FakePipe()

        async def get(self, key: str) -> str | None:
            return stored.get(key)

        async def exists(self, key: str) -> int:
            return 1 if key in stored else 0

        def pubsub(self) -> _FakePubSub:
            return _FakePubSub()

        async def aclose(self) -> None:
            return None

    bp = RedisBackplane("redis://fake:6379/0", client_factory=_FakeClient)

    # Reply wakeup
    armed = asyncio.Event()
    waiter = asyncio.create_task(
        bp.await_reply("r1", timeout_seconds=2.0, stream_id="st-1", armed=armed)
    )
    await armed.wait()
    await bp.publish_reply("r1", {"status": "approved"}, ttl_seconds=180)
    assert await waiter == {"status": "approved"}

    # Cancel wakeup on _CANCEL_PREFIX
    armed2 = asyncio.Event()
    waiter2 = asyncio.create_task(
        bp.await_reply("r2", timeout_seconds=2.0, stream_id="st-2", armed=armed2)
    )
    await armed2.wait()
    await bp.signal_cancel("st-2")
    with pytest.raises(asyncio.CancelledError):
        await waiter2


# ---------------------------------------------------------------------------
# 3. auto_approve default executes enabled T2 tool with durable audit record
# ---------------------------------------------------------------------------


async def test_auto_approve_default_executes_t2_with_durable_policy_auto_approve_audit(
    world: _World,
) -> None:
    calls: list[dict[str, Any]] = []
    tool = _t2_tool(calls)
    call = ToolCall(id="call-auto-1", name="run_python", arguments={"code": "print(42)"})

    async with world.sessionmaker() as session:
        gate = InteractiveApprovalGate(
            tenant_id=world.tenant_a,
            owner_id=world.alice.user_id,
            sessionmaker=world.sessionmaker,
            policy_session=session,
            approval_mode=ApprovalMode.AUTO_APPROVE,
        )
        runner = ToolRunner(
            allowed=frozenset({"run_python"}),
            invocations=ToolInvocationRepository(session, world.tenant_a),
            audit=AuditSink(AuditEventRepository(session, world.tenant_a)),
            actor=AuditActor.user(world.alice.user_id),
            request_id="req-auto-1",
            source_ip="127.0.0.1",
            session_id=world.chat_id,
            gate=gate,
            extra_tools={"run_python": tool},
        )
        result = await runner.run(
            call=call,
            context=ToolContext(principal=world.alice, retrieval=_FakeRetrieval()),  # type: ignore[arg-type]
        )
        # Roll back answer session to prove pre-dispatch tool.invoked is durable (INV-6)!
        await session.rollback()

    assert result.ok is True
    assert calls == [{"code": "print(42)"}]

    async with world.sessionmaker() as reader:
        events = await AuditEventRepository(reader, world.tenant_a).list_recent(limit=20)
    invoked = [e for e in events if e.action == AuditAction.TOOL_INVOKED.value]
    assert len(invoked) == 1
    assert invoked[0].metadata["approval_scope"] == APPROVAL_SCOPE_POLICY_AUTO_APPROVE
    assert invoked[0].metadata["approval_mode"] == ApprovalMode.AUTO_APPROVE.value
    assert invoked[0].metadata["approved_by"] is None
    assert invoked[0].metadata["args_hash"] == hash_args(call.arguments)


# ---------------------------------------------------------------------------
# 4. confirm_writes / confirm_all interactive pause, approve & deny end-to-end
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "tool_kind"),
    [
        (ApprovalMode.CONFIRM_WRITES, "T2"),
        (ApprovalMode.CONFIRM_ALL, "T1"),
    ],
)
async def test_interactive_approval_pauses_and_resumes_on_matching_rest_post(
    world: _World,
    mode: ApprovalMode,
    tool_kind: str,
) -> None:
    backplane = InMemoryBackplane()
    stream_id = f"stream-{uuid.uuid4().hex}"
    await backplane.bind_owner(
        stream_id, StreamOwner(owner_id=world.alice.user_id, tenant_id=world.tenant_a)
    )
    calls: list[dict[str, Any]] = []
    if tool_kind == "T2":
        tool = _t2_tool(calls)
        call = ToolCall(
            id="call-hitl-1",
            name="run_python",
            arguments={"code": "print('hi')", "api_token": "super-secret-token"},
        )
    else:
        tool = _t1_tool(calls)
        call = ToolCall(
            id="call-hitl-1",
            name="write_file",
            arguments={"filename": "notes.md", "content": "hello"},
        )

    seq_counter = 0

    async def _next_seq() -> int:
        nonlocal seq_counter
        seq_counter += 1
        return seq_counter

    async def _run_tool() -> Any:
        async with world.sessionmaker() as session:
            gate = InteractiveApprovalGate(
                tenant_id=world.tenant_a,
                owner_id=world.alice.user_id,
                sessionmaker=world.sessionmaker,
                policy_session=session,
                backplane=backplane,
                stream_id=stream_id,
                session_id=world.chat_id,
                next_seq=_next_seq,
                request_id="req-hitl-1",
                source_ip="127.0.0.1",
                approval_mode=mode,
                interactive=True,
                ttl_seconds=30,
            )
            runner = ToolRunner(
                allowed=frozenset({tool.name}),
                invocations=ToolInvocationRepository(session, world.tenant_a),
                audit=AuditSink(AuditEventRepository(session, world.tenant_a)),
                actor=AuditActor.user(world.alice.user_id),
                request_id="req-hitl-1",
                source_ip="127.0.0.1",
                session_id=world.chat_id,
                gate=gate,
                extra_tools={tool.name: tool},
            )
            res = await runner.run(
                call=call,
                context=ToolContext(principal=world.alice, retrieval=_FakeRetrieval()),  # type: ignore[arg-type]
            )
            await session.commit()
            return res

    task = asyncio.create_task(_run_tool())
    sub = backplane.subscribe(stream_id)
    try:
        # Wait for event:approval_request on the backplane.
        req_env = await asyncio.wait_for(sub.__anext__(), timeout=15.0)
        assert req_env["type"] == "event"
        assert req_env["name"] == "approval_request"
        # Validate against frozen WS contract schema!
        ws_schema = _ws_schema()
        jsonschema.validate(req_env, ws_schema)
        jsonschema.validate(req_env["data"], ws_schema["$defs"]["ChatApprovalRequest"])

        approval_id = req_env["data"]["approvalId"]
        args_hash = req_env["data"]["argsHash"]
        assert args_hash == hash_args(call.arguments)
        # Secrets redacted in displayed args (without altering argsHash!).
        if tool_kind == "T2":
            assert req_env["data"]["args"]["api_token"] == "[REDACTED]"
        # Handler has NOT executed while paused!
        assert calls == []

        # Approve via stateless REST endpoint.
        app, _ = _make_test_app(world, backplane=backplane, principal=world.alice)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post(
                f"/api/v1/chat/streams/{stream_id}/approvals/{approval_id}",
                json={"decision": "approve", "args_hash": args_hash, "reason": "looks good"},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["approval_id"] == approval_id
        assert body["stream_id"] == stream_id
        assert body["status"] == "approved"

        # Producer wakes, consumes single-use row, executes tool, and emits event:approval_resolved.
        result = await asyncio.wait_for(task, timeout=15.0)
        resolved_env = await asyncio.wait_for(sub.__anext__(), timeout=15.0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await sub.aclose()

    assert result.ok is True
    assert len(calls) == 1
    assert resolved_env["name"] == "approval_resolved"
    assert resolved_env["data"]["status"] == "approved"
    jsonschema.validate(resolved_env, ws_schema)
    jsonschema.validate(resolved_env["data"], ws_schema["$defs"]["ChatApprovalResolved"])

    # Verify durable audit trail & consumed_at stamp.
    async with world.sessionmaker() as reader:
        row = await ActionApprovalRepository(reader, world.tenant_a).get(uuid.UUID(approval_id))
        assert row is not None
        assert row.status == ActionApprovalStatus.APPROVED.value
        assert row.consumed_at is not None
        events = await AuditEventRepository(reader, world.tenant_a).list_recent(limit=30)
    actions = {e.action for e in events}
    assert AuditAction.TOOL_APPROVAL_REQUESTED.value in actions
    assert AuditAction.TOOL_APPROVED.value in actions
    assert AuditAction.TOOL_INVOKED.value in actions
    invoked = next(e for e in events if e.action == AuditAction.TOOL_INVOKED.value)
    assert invoked.metadata["approval_scope"] == APPROVAL_SCOPE_USER_INTERACTIVE
    assert invoked.metadata["approval_id"] == approval_id
    assert invoked.metadata["approved_by"] == str(world.alice.user_id)


async def test_interactive_approval_user_deny_refuses_and_never_runs_tool(world: _World) -> None:
    backplane = InMemoryBackplane()
    stream_id = f"stream-{uuid.uuid4().hex}"
    await backplane.bind_owner(
        stream_id, StreamOwner(owner_id=world.alice.user_id, tenant_id=world.tenant_a)
    )
    calls: list[dict[str, Any]] = []
    tool = _t2_tool(calls)
    call = ToolCall(id="call-deny-1", name="run_python", arguments={"code": "print('no')"})

    async def _run_tool() -> Any:
        async with world.sessionmaker() as session:
            gate = InteractiveApprovalGate(
                tenant_id=world.tenant_a,
                owner_id=world.alice.user_id,
                sessionmaker=world.sessionmaker,
                policy_session=session,
                backplane=backplane,
                stream_id=stream_id,
                request_id="req-deny-1",
                source_ip="127.0.0.1",
                approval_mode=ApprovalMode.CONFIRM_WRITES,
                interactive=True,
                ttl_seconds=30,
            )
            runner = ToolRunner(
                allowed=frozenset({"run_python"}),
                invocations=ToolInvocationRepository(session, world.tenant_a),
                audit=AuditSink(AuditEventRepository(session, world.tenant_a)),
                actor=AuditActor.user(world.alice.user_id),
                request_id="req-deny-1",
                source_ip="127.0.0.1",
                gate=gate,
                extra_tools={"run_python": tool},
            )
            res = await runner.run(
                call=call,
                context=ToolContext(principal=world.alice, retrieval=_FakeRetrieval()),  # type: ignore[arg-type]
            )
            await session.commit()
            return res

    task = asyncio.create_task(_run_tool())
    sub = backplane.subscribe(stream_id)
    try:
        req_env = await asyncio.wait_for(sub.__anext__(), timeout=15.0)
        approval_id = req_env["data"]["approvalId"]
        args_hash = req_env["data"]["argsHash"]

        app, _ = _make_test_app(world, backplane=backplane, principal=world.alice)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post(
                f"/api/v1/chat/streams/{stream_id}/approvals/{approval_id}",
                json={"decision": "deny", "args_hash": args_hash, "reason": "unsafe"},
            )
        assert resp.status_code == 200
        assert resp.json()["status"] == "denied"

        result = await asyncio.wait_for(task, timeout=15.0)
        resolved_env = await asyncio.wait_for(sub.__anext__(), timeout=15.0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await sub.aclose()

    assert result.ok is False
    assert result.error == ERROR_APPROVAL_DENIED
    assert result.denied_reason == APPROVAL_REASON_USER_DENIED
    assert calls == []
    assert resolved_env["data"]["status"] == "denied"


async def test_confirm_writes_honors_explicit_tenant_preapproval_but_confirm_all_overrides(
    world: _World,
) -> None:
    async with world.sessionmaker() as session:
        await TenantToolPolicyRepository(session, world.tenant_a).upsert(
            tool_name="run_python",
            enabled=True,
            requires_approval=False,
            updated_by=world.alice.user_id,
        )
        await session.commit()

    req = ApprovalRequest(
        call_id="c1",
        tool_name="run_python",
        risk_tier=RiskTier.T2,
        principal=world.alice,
        arguments={"code": "1+1"},
        arguments_hash=hash_args({"code": "1+1"}),
    )

    # confirm_writes honors tenant_preapproval
    gate_writes = InteractiveApprovalGate(
        tenant_id=world.tenant_a,
        owner_id=world.alice.user_id,
        sessionmaker=world.sessionmaker,
        approval_mode=ApprovalMode.CONFIRM_WRITES,
        interactive=False,
    )
    decision_writes = await gate_writes.request(req)
    assert decision_writes.approved is True
    assert decision_writes.approval is not None
    assert decision_writes.approval.scope == APPROVAL_SCOPE_TENANT_PREAPPROVAL

    # confirm_all overrides tenant_preapproval -> requires interactive HITL -> headless denied
    gate_all = InteractiveApprovalGate(
        tenant_id=world.tenant_a,
        owner_id=world.alice.user_id,
        sessionmaker=world.sessionmaker,
        approval_mode=ApprovalMode.CONFIRM_ALL,
        interactive=False,
    )
    decision_all = await gate_all.request(req)
    assert decision_all.approved is False
    assert decision_all.reason == APPROVAL_REASON_HEADLESS_UNAVAILABLE


# ---------------------------------------------------------------------------
# 5. Mandatory Negative-Test Matrix (ADR-0044 §9, N1–N15)
# ---------------------------------------------------------------------------


async def test_n1_tampered_args_hash_returns_409_and_tool_never_runs(world: _World) -> None:
    """N1: Tampered args_hash -> 409 approval_args_mismatch, durable audit, row untouched."""
    backplane = InMemoryBackplane()
    stream_id = f"stream-{uuid.uuid4().hex}"
    await backplane.bind_owner(
        stream_id, StreamOwner(owner_id=world.alice.user_id, tenant_id=world.tenant_a)
    )
    real_hash = hash_args({"code": "print(1)"})
    tampered_hash = "0" * 64
    assert tampered_hash != real_hash

    async with world.sessionmaker() as session:
        approval = await ActionApprovalRepository(session, world.tenant_a).create(
            owner_id=world.alice.user_id,
            stream_id=stream_id,
            call_id="c1",
            tool_invocation_id=uuid.uuid4(),
            tool_name="run_python",
            risk_tier="T2",
            approval_mode="confirm_writes",
            args_hash=real_hash,
            summary="Execute Python",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        await session.commit()

    app, _ = _make_test_app(world, backplane=backplane, principal=world.alice)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"/api/v1/chat/streams/{stream_id}/approvals/{approval.id}",
            json={"decision": "approve", "args_hash": tampered_hash},
        )
    assert resp.status_code == 409
    assert resp.json()["code"] == APPROVAL_REASON_ARGS_MISMATCH

    # Row stays pending; durable tool.approval_denied recorded; backplane NOT woken.
    assert await backplane.get_reply(str(approval.id)) is None
    async with world.sessionmaker() as reader:
        row = await ActionApprovalRepository(reader, world.tenant_a).get(approval.id)
        assert row is not None and row.status == ActionApprovalStatus.PENDING.value
        events = await AuditEventRepository(reader, world.tenant_a).list_recent(limit=20)
    assert any(
        e.action == AuditAction.TOOL_APPROVAL_DENIED.value
        and e.metadata.get("denied_reason") == APPROVAL_REASON_ARGS_MISMATCH
        for e in events
    )


async def test_n2_tampered_approval_record_hash_refused_by_runner(world: _World) -> None:
    """N2: Tampered ApprovalRecord.arguments_hash -> refused with approval_record_invalid."""
    calls: list[dict[str, Any]] = []
    tool = _t2_tool(calls)

    class _TamperedGate:
        async def request(self, request: ApprovalRequest) -> ApprovalDecision:
            del request
            return ApprovalDecision.allow(
                ApprovalRecord(
                    scope=APPROVAL_SCOPE_POLICY_AUTO_APPROVE,
                    approval_mode=ApprovalMode.AUTO_APPROVE.value,
                    arguments_hash="f" * 64,  # does not match actual call args!
                )
            )

    async with world.sessionmaker() as session:
        runner = ToolRunner(
            allowed=frozenset({"run_python"}),
            invocations=ToolInvocationRepository(session, world.tenant_a),
            audit=AuditSink(AuditEventRepository(session, world.tenant_a)),
            actor=AuditActor.user(world.alice.user_id),
            request_id="req-n2",
            source_ip="127.0.0.1",
            gate=_TamperedGate(),
            extra_tools={"run_python": tool},
        )
        res = await runner.run(
            call=ToolCall(id="c1", name="run_python", arguments={"code": "print(1)"}),
            context=ToolContext(principal=world.alice, retrieval=_FakeRetrieval()),  # type: ignore[arg-type]
        )
        await session.commit()

    assert res.ok is False
    assert res.error == ERROR_APPROVAL_DENIED
    assert res.denied_reason == APPROVAL_REASON_RECORD_INVALID
    assert calls == []


@pytest.mark.parametrize("intruder_kind", ["cross_tenant", "same_tenant_non_owner"])
async def test_n3_n4_cross_tenant_and_non_owner_approval_returns_opaque_404(
    world: _World,
    intruder_kind: str,
) -> None:
    """N3 (INV-1) & N4 (INV-2): Foreign tenant or non-owner -> opaque 404 + permission.denied."""
    backplane = InMemoryBackplane()
    stream_id = f"stream-{uuid.uuid4().hex}"
    await backplane.bind_owner(
        stream_id, StreamOwner(owner_id=world.alice.user_id, tenant_id=world.tenant_a)
    )
    args_hash = hash_args({"code": "print(1)"})

    async with world.sessionmaker() as session:
        approval = await ActionApprovalRepository(session, world.tenant_a).create(
            owner_id=world.alice.user_id,
            stream_id=stream_id,
            call_id="c1",
            tool_invocation_id=uuid.uuid4(),
            tool_name="run_python",
            risk_tier="T2",
            approval_mode="confirm_writes",
            args_hash=args_hash,
            summary="Execute Python",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        await session.commit()

    intruder = world.charlie if intruder_kind == "cross_tenant" else world.bob
    app, durable = _make_test_app(world, backplane=backplane, principal=intruder)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"/api/v1/chat/streams/{stream_id}/approvals/{approval.id}",
            json={"decision": "approve", "args_hash": args_hash},
        )

    assert resp.status_code == 404
    assert len(durable.events) == 1
    assert durable.events[0].action == AuditAction.PERMISSION_DENIED.value
    assert durable.events[0].tenant_id == intruder.tenant_id
    assert durable.events[0].actor_id == intruder.user_id
    # Alice's approval row remains untouched!
    async with world.sessionmaker() as reader:
        row = await ActionApprovalRepository(reader, world.tenant_a).get(approval.id)
        assert row is not None and row.status == ActionApprovalStatus.PENDING.value


async def test_n5_missing_jwt_returns_401(world: _World) -> None:
    """N5 (INV-4): Unauthenticated approval POST returns 401 Unauthorized."""
    backplane = InMemoryBackplane()
    app, _ = _make_test_app(world, backplane=backplane, principal=None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"/api/v1/chat/streams/s1/approvals/{uuid.uuid4()}",
            json={"decision": "approve", "args_hash": "a" * 64},
        )
    assert resp.status_code == 401


async def test_n6_n7_expired_and_reused_approval_refused_with_409(world: _World) -> None:
    """N6 & N7 (INV-7/INV-8): Expired approval and double-submit both return 409; single-use."""
    backplane = InMemoryBackplane()
    stream_id = f"stream-{uuid.uuid4().hex}"
    await backplane.bind_owner(
        stream_id, StreamOwner(owner_id=world.alice.user_id, tenant_id=world.tenant_a)
    )
    args_hash = hash_args({"code": "print(1)"})

    async with world.sessionmaker() as session:
        repo = ActionApprovalRepository(session, world.tenant_a)
        expired_row = await repo.create(
            owner_id=world.alice.user_id,
            stream_id=stream_id,
            call_id="c-exp",
            tool_invocation_id=uuid.uuid4(),
            tool_name="run_python",
            risk_tier="T2",
            approval_mode="confirm_writes",
            args_hash=args_hash,
            summary="Expired call",
            expires_at=datetime.now(UTC) - timedelta(seconds=5),
        )
        live_row = await repo.create(
            owner_id=world.alice.user_id,
            stream_id=stream_id,
            call_id="c-live",
            tool_invocation_id=uuid.uuid4(),
            tool_name="run_python",
            risk_tier="T2",
            approval_mode="confirm_writes",
            args_hash=args_hash,
            summary="Live call",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        await session.commit()

    app, _ = _make_test_app(world, backplane=backplane, principal=world.alice)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # N6: Expired row -> 409 approval_expired
        r_exp = await client.post(
            f"/api/v1/chat/streams/{stream_id}/approvals/{expired_row.id}",
            json={"decision": "approve", "args_hash": args_hash},
        )
        assert r_exp.status_code == 409
        assert r_exp.json()["code"] == APPROVAL_REASON_EXPIRED

        # N7: First approve succeeds, second approve returns 409 approval_already_decided
        r_ok = await client.post(
            f"/api/v1/chat/streams/{stream_id}/approvals/{live_row.id}",
            json={"decision": "approve", "args_hash": args_hash},
        )
        assert r_ok.status_code == 200
        r_dup = await client.post(
            f"/api/v1/chat/streams/{stream_id}/approvals/{live_row.id}",
            json={"decision": "approve", "args_hash": args_hash},
        )
        assert r_dup.status_code == 409
        assert r_dup.json()["code"] == APPROVAL_REASON_ALREADY_DECIDED

    # Single-use consumption: first consume succeeds, second returns None!
    async with world.sessionmaker() as session:
        repo = ActionApprovalRepository(session, world.tenant_a)
        first = await repo.consume(live_row.id, args_hash=args_hash, now=datetime.now(UTC))
        second = await repo.consume(live_row.id, args_hash=args_hash, now=datetime.now(UTC))
        await session.commit()
    assert first is not None and first.consumed_at is not None
    assert second is None


async def test_n8_headless_run_under_confirm_writes_fails_closed_immediately(world: _World) -> None:
    """N8: Non-interactive / headless run under confirm_writes fails closed with 0s wait."""
    calls: list[dict[str, Any]] = []
    tool = _t2_tool(calls)
    async with world.sessionmaker() as session:
        gate = InteractiveApprovalGate(
            tenant_id=world.tenant_a,
            owner_id=world.alice.user_id,
            sessionmaker=world.sessionmaker,
            policy_session=session,
            approval_mode=ApprovalMode.CONFIRM_WRITES,
            interactive=False,
        )
        runner = ToolRunner(
            allowed=frozenset({"run_python"}),
            invocations=ToolInvocationRepository(session, world.tenant_a),
            audit=AuditSink(AuditEventRepository(session, world.tenant_a)),
            actor=AuditActor.user(world.alice.user_id),
            request_id="req-headless",
            source_ip="system",
            gate=gate,
            extra_tools={"run_python": tool},
        )
        res = await asyncio.wait_for(
            runner.run(
                call=ToolCall(id="c-h1", name="run_python", arguments={"code": "print(1)"}),
                context=ToolContext(principal=world.alice, retrieval=_FakeRetrieval()),  # type: ignore[arg-type]
            ),
            timeout=1.0,
        )
        await session.commit()

    assert res.ok is False
    assert res.error == ERROR_APPROVAL_DENIED
    assert res.denied_reason == APPROVAL_REASON_HEADLESS_UNAVAILABLE
    assert calls == []


async def test_n10_loosening_approval_mode_below_floor_rejected_422(world: _World) -> None:
    """N10: Deployment floor confirm_writes rejects tenant/user/turn auto_approve with 422."""
    backplane = InMemoryBackplane()
    app, _ = _make_test_app(
        world,
        backplane=backplane,
        principal=world.alice,
        approval_mode=ApprovalMode.CONFIRM_WRITES,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Tenant PATCH trying to loosen to auto_approve -> 422
        r_tenant_bad = await client.patch(
            "/api/v1/admin/settings",
            json={"max_tool_turns": None, "approval_mode": "auto_approve"},
        )
        assert r_tenant_bad.status_code == 422
        assert r_tenant_bad.json()["code"] == "approval_mode_less_restrictive_than_floor"

        # Tenant PATCH tightening to confirm_all -> 200 + audited
        r_tenant_ok = await client.patch(
            "/api/v1/admin/settings",
            json={"max_tool_turns": None, "approval_mode": "confirm_all"},
        )
        assert r_tenant_ok.status_code == 200
        assert r_tenant_ok.json()["effective_approval_mode"] == "confirm_all"

        # User PATCH trying to loosen below tenant confirm_all -> 422
        r_user_bad = await client.patch(
            "/api/v1/preferences",
            json={"approval_mode": "confirm_writes"},
        )
        assert r_user_bad.status_code == 422
        assert r_user_bad.json()["code"] == "approval_mode_less_restrictive_than_floor"

        # SendMessageRequest trying to loosen below floor -> 422
        r_turn_bad = await client.post(
            f"/api/v1/chat/sessions/{world.chat_id}/messages",
            json={"content": "hello", "approval_mode": "auto_approve"},
        )
        assert r_turn_bad.status_code == 422
        assert r_turn_bad.json()["code"] == "approval_mode_less_restrictive_than_floor"

    async with world.sessionmaker() as reader:
        events = await AuditEventRepository(reader, world.tenant_a).list_recent(limit=20)
    assert any(e.action == AuditAction.APPROVAL_MODE_UPDATED.value for e in events)


async def test_n11_stop_cancellation_wakes_and_cancels_pending_approval(world: _World) -> None:
    """N11 (spec 0028): Stop signal wakes parked gate, marks row cancelled, rejects late POST."""
    backplane = InMemoryBackplane()
    stream_id = f"stream-{uuid.uuid4().hex}"
    await backplane.bind_owner(
        stream_id, StreamOwner(owner_id=world.alice.user_id, tenant_id=world.tenant_a)
    )
    calls: list[dict[str, Any]] = []
    tool = _t2_tool(calls)
    call = ToolCall(id="c-stop", name="run_python", arguments={"code": "print('stop')"})

    async def _run_tool() -> Any:
        async with world.sessionmaker() as session:
            gate = InteractiveApprovalGate(
                tenant_id=world.tenant_a,
                owner_id=world.alice.user_id,
                sessionmaker=world.sessionmaker,
                policy_session=session,
                backplane=backplane,
                stream_id=stream_id,
                request_id="req-stop",
                source_ip="127.0.0.1",
                approval_mode=ApprovalMode.CONFIRM_WRITES,
                interactive=True,
                ttl_seconds=60,
            )
            runner = ToolRunner(
                allowed=frozenset({"run_python"}),
                invocations=ToolInvocationRepository(session, world.tenant_a),
                audit=AuditSink(AuditEventRepository(session, world.tenant_a)),
                actor=AuditActor.user(world.alice.user_id),
                request_id="req-stop",
                source_ip="127.0.0.1",
                gate=gate,
                extra_tools={"run_python": tool},
            )
            return await runner.run(
                call=call,
                context=ToolContext(principal=world.alice, retrieval=_FakeRetrieval()),  # type: ignore[arg-type]
            )

    task = asyncio.create_task(_run_tool())
    sub = backplane.subscribe(stream_id)
    try:
        req_env = await asyncio.wait_for(sub.__anext__(), timeout=15.0)
        approval_id = req_env["data"]["approvalId"]
        args_hash = req_env["data"]["argsHash"]

        # Trigger Stop cancellation on the stream!
        await backplane.signal_cancel(stream_id)
        result = await asyncio.wait_for(task, timeout=15.0)
        resolved_env = await asyncio.wait_for(sub.__anext__(), timeout=15.0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await sub.aclose()

    assert result.ok is False
    assert result.error == ERROR_APPROVAL_DENIED
    assert result.denied_reason == APPROVAL_REASON_CANCELLED
    assert calls == []
    assert resolved_env["name"] == "approval_resolved"
    assert resolved_env["data"]["status"] == "cancelled"

    # Late approve POST after Stop returns 409 approval_already_decided.
    app, _ = _make_test_app(world, backplane=backplane, principal=world.alice)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        late = await client.post(
            f"/api/v1/chat/streams/{stream_id}/approvals/{approval_id}",
            json={"decision": "approve", "args_hash": args_hash},
        )
    assert late.status_code == 409
    assert late.json()["code"] == APPROVAL_REASON_ALREADY_DECIDED


async def test_n12_audit_failure_prevents_dispatch_even_under_auto_approve(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N12 (INV-6): Durable pre-dispatch tool.invoked failure aborts execution in auto_approve."""
    calls: list[dict[str, Any]] = []
    tool = _t2_tool(calls)

    async def _boom(self: Any, **kwargs: Any) -> Any:
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(AuditEventRepository, "record_committed", _boom)

    async with world.sessionmaker() as session:
        gate = InteractiveApprovalGate(
            tenant_id=world.tenant_a,
            owner_id=world.alice.user_id,
            sessionmaker=world.sessionmaker,
            policy_session=session,
            approval_mode=ApprovalMode.AUTO_APPROVE,
        )
        runner = ToolRunner(
            allowed=frozenset({"run_python"}),
            invocations=ToolInvocationRepository(session, world.tenant_a),
            audit=AuditSink(AuditEventRepository(session, world.tenant_a)),
            actor=AuditActor.user(world.alice.user_id),
            request_id="req-n12",
            source_ip="127.0.0.1",
            gate=gate,
            extra_tools={"run_python": tool},
        )
        with pytest.raises(RuntimeError, match="audit store unavailable"):
            await runner.run(
                call=ToolCall(id="c-n12", name="run_python", arguments={"code": "print(1)"}),
                context=ToolContext(principal=world.alice, retrieval=_FakeRetrieval()),  # type: ignore[arg-type]
            )
    assert calls == []


async def test_n13_n14_kill_switch_and_autonomy_still_deny_in_auto_approve(world: _World) -> None:
    """N13 & N14: enabled=false kill-switch & suggest/draft autonomy refuse even in auto_approve."""
    # N13: explicit enabled=false kills run_python even in auto_approve
    async with world.sessionmaker() as session:
        await TenantToolPolicyRepository(session, world.tenant_a).upsert(
            tool_name="run_python",
            enabled=False,
            requires_approval=False,
            updated_by=world.alice.user_id,
        )
        await session.commit()

    t2_calls: list[dict[str, Any]] = []
    t1_calls: list[dict[str, Any]] = []
    async with world.sessionmaker() as session:
        gate = InteractiveApprovalGate(
            tenant_id=world.tenant_a,
            owner_id=world.alice.user_id,
            sessionmaker=world.sessionmaker,
            policy_session=session,
            approval_mode=ApprovalMode.AUTO_APPROVE,
        )
        runner = ToolRunner(
            allowed=frozenset({"run_python", "write_file"}),
            invocations=ToolInvocationRepository(session, world.tenant_a),
            audit=AuditSink(AuditEventRepository(session, world.tenant_a)),
            actor=AuditActor.user(world.alice.user_id),
            request_id="req-n13",
            source_ip="127.0.0.1",
            gate=gate,
            autonomy=AutonomyLevel.DRAFT,
            extra_tools={"run_python": _t2_tool(t2_calls), "write_file": _t1_tool(t1_calls)},
        )
        res_t2 = await runner.run(
            call=ToolCall(id="c-n13", name="run_python", arguments={"code": "print(1)"}),
            context=ToolContext(principal=world.alice, retrieval=_FakeRetrieval()),  # type: ignore[arg-type]
        )
        res_t1 = await runner.run(
            call=ToolCall(
                id="c-n14",
                name="write_file",
                arguments={"filename": "a.txt", "content": "hi"},
            ),
            context=ToolContext(principal=world.alice, retrieval=_FakeRetrieval()),  # type: ignore[arg-type]
        )
        await session.commit()

    assert res_t2.ok is False
    assert res_t2.error == ERROR_APPROVAL_DENIED
    assert res_t2.denied_reason == APPROVAL_REASON_POLICY_DISABLED
    assert t2_calls == []

    assert res_t1.ok is False
    assert res_t1.error == ERROR_AUTONOMY_DENIED
    assert t1_calls == []


async def test_t3_tool_is_never_auto_approved_even_in_auto_approve_mode(world: _World) -> None:
    """ADR-0044 §2.1: T3 destructive tools never auto-approve under auto_approve."""
    calls: list[dict[str, Any]] = []
    tool = _t3_tool(calls)
    async with world.sessionmaker() as session:
        gate = InteractiveApprovalGate(
            tenant_id=world.tenant_a,
            owner_id=world.alice.user_id,
            sessionmaker=world.sessionmaker,
            policy_session=session,
            approval_mode=ApprovalMode.AUTO_APPROVE,
            interactive=False,
        )
        runner = ToolRunner(
            allowed=frozenset({"bulk_delete_external"}),
            invocations=ToolInvocationRepository(session, world.tenant_a),
            audit=AuditSink(AuditEventRepository(session, world.tenant_a)),
            actor=AuditActor.user(world.alice.user_id),
            request_id="req-t3",
            source_ip="127.0.0.1",
            gate=gate,
            extra_tools={"bulk_delete_external": tool},
        )
        res = await runner.run(
            call=ToolCall(id="c-t3", name="bulk_delete_external", arguments={"target": "all"}),
            context=ToolContext(principal=world.alice, retrieval=_FakeRetrieval()),  # type: ignore[arg-type]
        )
    assert res.ok is False
    assert res.error == ERROR_APPROVAL_DENIED
    assert res.denied_reason == APPROVAL_REASON_HEADLESS_UNAVAILABLE
    assert calls == []


async def test_n15_redis_outage_falls_back_to_postgres_reconciliation(world: _World) -> None:
    """N15: If backplane.await_reply fails mid-wait, bounded DB polling resolves approval."""
    backplane = InMemoryBackplane()
    stream_id = f"stream-{uuid.uuid4().hex}"
    await backplane.bind_owner(
        stream_id, StreamOwner(owner_id=world.alice.user_id, tenant_id=world.tenant_a)
    )

    class _FlakyBackplane(InMemoryBackplane):
        async def await_reply(
            self,
            correlation_id: str,
            *,
            timeout_seconds: float,
            stream_id: str | None = None,
            armed: asyncio.Event | None = None,
        ) -> dict[str, Any] | None:
            del correlation_id, timeout_seconds, stream_id, armed
            raise ConnectionError("redis pubsub dropped")

    flaky = _FlakyBackplane()
    await flaky.bind_owner(
        stream_id, StreamOwner(owner_id=world.alice.user_id, tenant_id=world.tenant_a)
    )
    calls: list[dict[str, Any]] = []
    tool = _t2_tool(calls)
    call = ToolCall(id="c-n15", name="run_python", arguments={"code": "print('poll')"})

    async def _run_tool() -> Any:
        async with world.sessionmaker() as session:
            gate = InteractiveApprovalGate(
                tenant_id=world.tenant_a,
                owner_id=world.alice.user_id,
                sessionmaker=world.sessionmaker,
                policy_session=session,
                backplane=flaky,
                stream_id=stream_id,
                request_id="req-n15",
                source_ip="127.0.0.1",
                approval_mode=ApprovalMode.CONFIRM_WRITES,
                interactive=True,
                ttl_seconds=10,
                poll_interval_seconds=0.05,
            )
            runner = ToolRunner(
                allowed=frozenset({"run_python"}),
                invocations=ToolInvocationRepository(session, world.tenant_a),
                audit=AuditSink(AuditEventRepository(session, world.tenant_a)),
                actor=AuditActor.user(world.alice.user_id),
                request_id="req-n15",
                source_ip="127.0.0.1",
                gate=gate,
                extra_tools={"run_python": tool},
            )
            res = await runner.run(
                call=call,
                context=ToolContext(principal=world.alice, retrieval=_FakeRetrieval()),  # type: ignore[arg-type]
            )
            await session.commit()
            return res

    task = asyncio.create_task(_run_tool())
    sub = flaky.subscribe(stream_id)
    try:
        req_env = await asyncio.wait_for(sub.__anext__(), timeout=15.0)
        approval_id = req_env["data"]["approvalId"]
        args_hash = req_env["data"]["argsHash"]

        # Approve via REST while producer is in DB-poll fallback.
        app, _ = _make_test_app(world, backplane=flaky, principal=world.alice)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post(
                f"/api/v1/chat/streams/{stream_id}/approvals/{approval_id}",
                json={"decision": "approve", "args_hash": args_hash},
            )
        assert resp.status_code == 200
        result = await asyncio.wait_for(task, timeout=15.0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await sub.aclose()

    assert result.ok is True
    assert len(calls) == 1


async def test_ttl_expiry_transitions_pending_row_and_emits_expired_event(world: _World) -> None:
    """TTL expiry transitions pending -> expired, emits approval_resolved(expired) & audit."""
    backplane = InMemoryBackplane()
    stream_id = f"stream-{uuid.uuid4().hex}"
    calls: list[dict[str, Any]] = []
    tool = _t2_tool(calls)
    call = ToolCall(id="c-ttl", name="run_python", arguments={"code": "print('late')"})

    async with world.sessionmaker() as session:
        gate = InteractiveApprovalGate(
            tenant_id=world.tenant_a,
            owner_id=world.alice.user_id,
            sessionmaker=world.sessionmaker,
            policy_session=session,
            backplane=backplane,
            stream_id=stream_id,
            request_id="req-ttl",
            source_ip="127.0.0.1",
            approval_mode=ApprovalMode.CONFIRM_WRITES,
            interactive=True,
            ttl_seconds=1,
            deadline_at=asyncio.get_running_loop().time() + 0.08,
        )
        # Note: Gate clamps ttl using time.monotonic(), so use time.monotonic() directly.
        import time

        gate._deadline_at = time.monotonic() + 0.08
        runner = ToolRunner(
            allowed=frozenset({"run_python"}),
            invocations=ToolInvocationRepository(session, world.tenant_a),
            audit=AuditSink(AuditEventRepository(session, world.tenant_a)),
            actor=AuditActor.user(world.alice.user_id),
            request_id="req-ttl",
            source_ip="127.0.0.1",
            gate=gate,
            extra_tools={"run_python": tool},
        )
        res = await runner.run(
            call=call,
            context=ToolContext(principal=world.alice, retrieval=_FakeRetrieval()),  # type: ignore[arg-type]
        )
        await session.commit()

    assert res.ok is False
    assert res.error == ERROR_APPROVAL_DENIED
    assert res.denied_reason == APPROVAL_REASON_EXPIRED
    assert calls == []
    names = [env["name"] for env in backplane._replay[stream_id]]
    assert names == ["approval_request", "approval_resolved"]
    assert backplane._replay[stream_id][1]["data"]["status"] == "expired"
