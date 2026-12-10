"""Read-only assistant test/preview/debug harness tests (E6-5, issue #215).

Drives :meth:`app.services.assistant_test_service.AssistantTestService.run_test`
**end-to-end offline**: scripted fake gateways emit the tool-aware stream (a write
tool, a code tool, a search), a permission-aware fake retrieval returns only what a
principal may see, and a SQLite DB captures (or, crucially, does NOT capture) any
side effects. These pin the load-bearing properties of the harness:

* AC-1 (negative): a test run that would call ``write_file`` performs **no real
  write** — the tool is *simulated* (its result says ``simulated``), and NO artifact
  / chat-session / message row is persisted (the internal transcript is rolled back).
  ``run_python`` is *denied* (no sandbox seam wired) — no code run.
* AC-3: the debug trace shows the prompt, the retrieval grounding, each tool call
  with args + result, the outputs, and a duration.
* INV-1/INV-2 (negative): a cross-tenant / non-owned assistant id → 404.
* INV-6: a test run audits ``assistant.tested`` (actor = the caller).

The offline engine is shared: ``execute``'s runtime writes through an injected
non-committing session (the service rolls it back), so a preview leaves the DB clean.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.auth.principal import Principal
from app.core.errors import NotFoundError
from app.db import models
from app.db.repositories import (
    AssistantRepository,
    AuditEventRepository,
    ChatSessionRepository,
    ChunkInput,
    ChunkRepository,
    CollectionRepository,
    DocumentRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.entities import (
    AutonomyLevel,
    KnowledgeScope,
    Role,
)
from app.domain.llm import StreamEvent, ToolCall
from app.domain.retrieval import DocumentMatch, DocumentText, RetrievedPassage
from app.llm import LLMGateway
from app.services import assistant_test_service
from app.services.assistant_test_service import AssistantTestService
from app.services.audit import AuditSink
from tests._audit_helpers import (
    RecordingDurableAuditTransactions,
    denial_context_from_session,
)
from tests._db_helpers import copy_sqlite_schema
from tests._retrieval_helpers import UUIDDocumentResolver

# --- Fakes ------------------------------------------------------------------


class _SearchThenAnswerGateway:
    """Searches once, then answers from the retrieved passage (the grounded path)."""

    def __init__(self, *, cite_passages: bool = False) -> None:
        self._cite_passages = cite_passages

    def _citation_suffix(self, messages: list[object]) -> str:
        if not self._cite_passages:
            return ""
        for message in reversed(messages):
            role = getattr(message, "role", None)
            if getattr(role, "value", None) != "tool":
                continue
            content = str(getattr(message, "content", ""))
            match = re.search(r"\[(S[1-9][0-9]*)\]", content)
            if match is not None:
                return f" [{match.group(1)}]"
        return ""

    async def stream_tools(
        self,
        messages: object,
        *,
        tools: object,
        model: object = None,
        tool_choice: object = None,
        api_key: object = None,
        api_base: object = None,
        tenant_id: object = None,
        user_id: object = None,
        session_id: object = None,
        max_tokens: object = None,
    ) -> AsyncIterator[StreamEvent]:
        msgs = list(messages)  # type: ignore[arg-type]
        has_tool_result = any(getattr(m, "role", None).value == "tool" for m in msgs)
        if tool_choice == "none" or has_tool_result:
            yield StreamEvent(
                text=f"The 2024 standard deduction is $14,600.{self._citation_suffix(msgs)}"
            )
            yield StreamEvent(finish_reason="stop")
        else:
            yield StreamEvent(
                tool_calls=(ToolCall(id="c1", name="search_text", arguments={"query": "x"}),),
                finish_reason="tool_calls",
            )


class _WriteFileGateway:
    """Calls ``write_file`` once, then answers — the write-tier tool under test."""

    async def stream_tools(
        self,
        messages: object,
        *,
        tools: object,
        model: object = None,
        tool_choice: object = None,
        api_key: object = None,
        api_base: object = None,
        tenant_id: object = None,
        user_id: object = None,
        session_id: object = None,
        max_tokens: object = None,
    ) -> AsyncIterator[StreamEvent]:
        msgs = list(messages)  # type: ignore[arg-type]
        has_tool_result = any(getattr(m, "role", None).value == "tool" for m in msgs)
        if tool_choice == "none" or has_tool_result:
            yield StreamEvent(text="Done — I prepared the report.")
            yield StreamEvent(finish_reason="stop")
        else:
            yield StreamEvent(
                tool_calls=(
                    ToolCall(
                        id="w1",
                        name="write_file",
                        arguments={
                            "filename": "report.md",
                            "content_type": "text/markdown",
                            "content": "# Report\nhello",
                        },
                    ),
                ),
                finish_reason="tool_calls",
            )


class _RunPythonGateway:
    """Calls ``run_python`` once, then answers — the T2 code tool (must be denied)."""

    async def stream_tools(
        self,
        messages: object,
        *,
        tools: object,
        model: object = None,
        tool_choice: object = None,
        api_key: object = None,
        api_base: object = None,
        tenant_id: object = None,
        user_id: object = None,
        session_id: object = None,
        max_tokens: object = None,
    ) -> AsyncIterator[StreamEvent]:
        msgs = list(messages)  # type: ignore[arg-type]
        has_tool_result = any(getattr(m, "role", None).value == "tool" for m in msgs)
        if tool_choice == "none" or has_tool_result:
            yield StreamEvent(text="I could not run code in this preview.")
            yield StreamEvent(finish_reason="stop")
        else:
            yield StreamEvent(
                tool_calls=(ToolCall(id="p1", name="run_python", arguments={"code": "print(1)"}),),
                finish_reason="tool_calls",
            )


class _Retrieval(UUIDDocumentResolver):
    """Returns the fixed passage only to test principals explicitly granted access."""

    def __init__(self, passage: RetrievedPassage, *, allowed_users: set[uuid.UUID]) -> None:
        self._passage = passage
        self._allowed_users = allowed_users

    async def search_text(
        self,
        *,
        principal: object,
        query: str,
        k: int,
        collection_ids: object = None,
        # The @-mention narrowing filter (#434) — the impl always passes it, so
        # every fake must accept it (the #418 lesson, applied to retrieval).
        document_ids: object = None,
    ) -> list[RetrievedPassage]:
        if getattr(principal, "user_id", None) not in self._allowed_users:
            return []
        return [self._passage]

    async def read_passages(
        self,
        *,
        principal: object,
        chunk_ids: list[uuid.UUID],
        collection_ids: object = None,
        document_ids: object = None,
    ) -> list[RetrievedPassage]:
        """Re-read only the caller-permitted passage returned by search_text."""
        del collection_ids
        if getattr(principal, "user_id", None) not in self._allowed_users:
            return []
        if self._passage.chunk_id not in chunk_ids:
            return []
        if document_ids is not None and self._passage.document_id not in document_ids:
            return []
        return [self._passage]

    async def search_documents(
        self, *, principal: object, name_or_query: str, k: int = 10
    ) -> list[DocumentMatch]:
        return []

    async def get_document(self, *, principal: object, document_id: object) -> DocumentText | None:
        return None


# --- Fixture: SQLite engine + seeded tenant/assistant/document --------------


class _Ctx:
    def __init__(
        self,
        *,
        sessionmaker: async_sessionmaker[AsyncSession],
        tenant_a: uuid.UUID,
        tenant_b: uuid.UUID,
        alice: Principal,
        bob: Principal,
        assistant_id: uuid.UUID,
        document_id: uuid.UUID,
        chunk_id: uuid.UUID,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b
        self.alice = alice
        self.bob = bob
        self.assistant_id = assistant_id
        self.document_id = document_id
        self.chunk_id = chunk_id


@pytest_asyncio.fixture
async def ctx(
    monkeypatch: pytest.MonkeyPatch,
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> AsyncIterator[_Ctx]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    factory = async_sessionmaker(
        bind=engine,
        expire_on_commit=False,
        info={"durable_audit_ledger": durable_audit_ledger},
    )
    monkeypatch.setattr("app.db.session.get_sessionmaker", lambda settings=None: factory)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        async with factory() as seed:
            ta = await TenantRepository(seed).create(name="Acme")
            tb = await TenantRepository(seed).create(name="Globex")
            alice = await UserRepository(seed, ta.id).create(
                email="alice@acme.test", password_hash="x", roles=[Role.MEMBER]
            )
            bob = await UserRepository(seed, ta.id).create(
                email="bob@acme.test", password_hash="x", roles=[Role.MEMBER]
            )
            coll = await CollectionRepository(seed, ta.id).create(owner_id=alice.id, name="c")
            doc = await DocumentRepository(seed, ta.id).create(
                owner_id=alice.id,
                collection_id=coll.id,
                filename="taxes.pdf",
                mime_type="application/pdf",
                size_bytes=10,
                storage_key=f"{ta.id}/taxes.pdf",
                acl_enforced=False,
            )
            chunks = await ChunkRepository(seed, ta.id).replace_for_document(
                doc.id,
                [
                    ChunkInput(
                        text="The standard deduction for 2024 is $14,600.",
                        char_start=100,
                        char_end=143,
                    )
                ],
            )
            # A DRAFT assistant owned by alice, whose allow-list offers the write +
            # code tools (so a test run exercises the simulate/deny seam).
            assistant = await AssistantRepository(seed, ta.id).create(
                owner_id=alice.id,
                name="Report builder",
                instructions="You are a tax report builder.",
                knowledge_scope=KnowledgeScope.empty(),
                tool_allowlist=("search_text", "write_file", "run_python"),
                autonomy_level=AutonomyLevel.SUGGEST,
                backup_owner_id=bob.id,
            )
            await seed.commit()
            yield _Ctx(
                sessionmaker=factory,
                tenant_a=ta.id,
                tenant_b=tb.id,
                alice=Principal(user_id=alice.id, tenant_id=ta.id, roles=(Role.MEMBER,)),
                bob=Principal(user_id=bob.id, tenant_id=ta.id, roles=(Role.MEMBER,)),
                assistant_id=assistant.id,
                document_id=doc.id,
                chunk_id=chunks[0].id,
            )
    finally:
        await engine.dispose()


def _passage(ctx: _Ctx) -> RetrievedPassage:
    return RetrievedPassage(
        chunk_id=ctx.chunk_id,
        document_id=ctx.document_id,
        document_name="taxes.pdf",
        ord=0,
        text="The standard deduction for 2024 is $14,600.",
        char_start=100,
        char_end=143,
        score=0.9,
    )


def _patch_runtime(monkeypatch: pytest.MonkeyPatch, *, gateway: object, retrieval: object) -> None:
    """Wire the fake gateway + retrieval into the runtime the test service builds."""
    real_cls = assistant_test_service.ChatRuntime

    def _factory(**kwargs: object) -> object:
        kwargs["gateway"] = gateway
        kwargs["retrieval_factory"] = lambda _session: retrieval
        return real_cls(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(assistant_test_service, "ChatRuntime", _factory)


async def _service(
    ctx: _Ctx, session: AsyncSession, *, principal: Principal
) -> AssistantTestService:
    return AssistantTestService(
        session,
        principal=principal,
        gateway=LLMGateway.__new__(LLMGateway),  # never called (runtime is patched)
        audit=AuditSink(AuditEventRepository(session, principal.tenant_id)),
        denials=denial_context_from_session(
            session,
            principal.tenant_id,
            principal.user_id,
            request_id="test-req",
            source_ip="127.0.0.1",
        ),
        runtime_sessionmaker=ctx.sessionmaker,
    )


async def _count(session: AsyncSession, model: type, tenant_id: uuid.UUID) -> int:
    stmt = select(func.count()).select_from(model).where(model.tenant_id == tenant_id)
    return int((await session.execute(stmt)).scalar_one())


# --- AC-1 (negative): a test run performs NO real write ---------------------


@pytest.mark.xfail(
    reason=(
        "Known bug #421: the preview harness seeds SUGGEST autonomy, so the #218 "
        "autonomy gate denies the T1 write_file BEFORE the simulate_writes handler "
        "path runs (autonomy_denied instead of a simulated ok=True). Product-behavior "
        "decision pending (force act_auto in preview?). strict=True so this flips to a "
        "failure the moment #421 is fixed and the xfail must be removed."
    ),
    strict=True,
)
async def test_write_file_is_simulated_no_artifact_or_transcript(
    ctx: _Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: a write tool is *simulated*, and NO artifact / chat session / message persists."""
    _patch_runtime(
        monkeypatch,
        gateway=_WriteFileGateway(),
        retrieval=_Retrieval(_passage(ctx), allowed_users={ctx.alice.user_id}),
    )

    async with ctx.sessionmaker() as session:
        service = await _service(ctx, session, principal=ctx.alice)
        trace = await service.run_test(ctx.assistant_id, input_text="build the report")
        await session.commit()

    # The write_file call is in the trace and its result is a SIMULATION, not a write.
    write_calls = [c for c in trace.tool_calls if c["tool"] == "write_file"]
    assert len(write_calls) == 1
    result = write_calls[0]["result"]
    assert result is not None and result["ok"] is True
    assert "simulated" in str(result["summary"]).lower()

    # No real side effect: no artifact row, no chat session, no message persisted.
    async with ctx.sessionmaker() as session:
        assert await _count(session, models.Artifact, ctx.tenant_a) == 0
        assert await _count(session, models.ChatSession, ctx.tenant_a) == 0
        assert await _count(session, models.Message, ctx.tenant_a) == 0
        # Belt-and-braces: the repositories agree (nothing under alice/session).
        sessions = await ChatSessionRepository(session, ctx.tenant_a).list_for_owner(
            ctx.alice.user_id
        )
        assert sessions == []


async def test_run_python_is_denied_no_code_run(ctx: _Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-1/AC-N: the T2 code tool is DENIED in a preview (no sandbox seam) — no code run."""
    _patch_runtime(
        monkeypatch,
        gateway=_RunPythonGateway(),
        retrieval=_Retrieval(_passage(ctx), allowed_users={ctx.alice.user_id}),
    )

    async with ctx.sessionmaker() as session:
        service = await _service(ctx, session, principal=ctx.alice)
        trace = await service.run_test(ctx.assistant_id, input_text="crunch numbers")
        await session.commit()

    py_calls = [c for c in trace.tool_calls if c["tool"] == "run_python"]
    assert len(py_calls) == 1
    result = py_calls[0]["result"]
    # Denied (ok=False) — the sandbox seam is not wired for a test run, so no
    # container launched and no code_runs row exists.
    assert result is not None and result["ok"] is False
    async with ctx.sessionmaker() as session:
        assert await _count(session, models.CodeRun, ctx.tenant_a) == 0


# --- AC-3: the debug trace shows prompt + retrieval + tool calls + timing ----


async def test_debug_trace_has_prompt_retrieval_tools_outputs_timing(
    ctx: _Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: the trace carries the effective prompt, retrieval, tool calls, outputs, timing."""
    _patch_runtime(
        monkeypatch,
        gateway=_SearchThenAnswerGateway(cite_passages=True),
        retrieval=_Retrieval(_passage(ctx), allowed_users={ctx.alice.user_id}),
    )

    async with ctx.sessionmaker() as session:
        service = await _service(ctx, session, principal=ctx.alice)
        trace = await service.run_test(ctx.assistant_id, input_text="what is the deduction?")
        await session.commit()

    # Prompt is the persona-augmented system prompt (instructions prepend grounding).
    assert "tax report builder" in trace.prompt
    assert trace.input == "what is the deduction?"
    assert trace.model  # a resolved model id
    # Retrieval grounding: exactly the permitted passage the tool returned (INV-3).
    assert len(trace.retrieval) == 1
    assert trace.retrieval[0]["documentName"] == "taxes.pdf"
    # A tool call with args + result is in the trace.
    search_calls = [c for c in trace.tool_calls if c["tool"] == "search_text"]
    assert len(search_calls) == 1
    assert search_calls[0]["args"] == {"query": "x"}
    assert search_calls[0]["result"] is not None
    # Outputs + timing + success.
    assert "14,600" in trace.outputs
    assert trace.succeeded is True
    assert trace.errors == []
    assert trace.duration_ms >= 0


# --- INV-1/INV-2 (negative): cross-tenant / non-owned assistant → 404 --------


async def test_cross_tenant_assistant_is_404(ctx: _Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    """INV-1: an assistant in tenant A is invisible to a caller in tenant B (404)."""
    _patch_runtime(
        monkeypatch,
        gateway=_SearchThenAnswerGateway(),
        retrieval=_Retrieval(_passage(ctx), allowed_users={ctx.alice.user_id}),
    )
    stranger = Principal(user_id=uuid.uuid4(), tenant_id=ctx.tenant_b, roles=(Role.MEMBER,))
    async with ctx.sessionmaker() as session:
        service = await _service(ctx, session, principal=stranger)
        with pytest.raises(NotFoundError):
            await service.run_test(ctx.assistant_id, input_text="hi")
        denied = session.info["durable_audit_ledger"].events
        assert len(denied) == 1
        assert denied[0].tenant_id == ctx.tenant_b
        assert denied[0].actor_id == stranger.user_id
        assert denied[0].metadata == {
            "attempted_action": "assistant.test",
            "reason": "not_visible",
        }


async def test_non_owner_assistant_is_404(ctx: _Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    """INV-2: a non-owner (same tenant, not admin) cannot test another user's draft (404)."""
    _patch_runtime(
        monkeypatch,
        gateway=_SearchThenAnswerGateway(),
        retrieval=_Retrieval(_passage(ctx), allowed_users={ctx.alice.user_id}),
    )
    async with ctx.sessionmaker() as session:
        service = await _service(ctx, session, principal=ctx.bob)  # bob does not own it
        with pytest.raises(NotFoundError):
            await service.run_test(ctx.assistant_id, input_text="hi")
        denied = session.info["durable_audit_ledger"].events
        assert len(denied) == 1
        assert denied[0].actor_id == ctx.bob.user_id


async def test_unknown_assistant_is_404_with_exactly_one_safe_denial(
    ctx: _Ctx,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown id is indistinguishable from private and has the same envelope."""
    _patch_runtime(
        monkeypatch,
        gateway=_SearchThenAnswerGateway(),
        retrieval=_Retrieval(_passage(ctx), allowed_users={ctx.alice.user_id}),
    )
    unknown_id = uuid.uuid4()
    async with ctx.sessionmaker() as session:
        service = await _service(ctx, session, principal=ctx.alice)
        with pytest.raises(NotFoundError):
            await service.run_test(unknown_id, input_text="hi")
        denied = session.info["durable_audit_ledger"].events
        assert len(denied) == 1
        assert denied[0].resource_id == str(unknown_id)
        assert denied[0].metadata == {
            "attempted_action": "assistant.test",
            "reason": "not_visible",
        }


async def test_test_denial_fails_closed_when_durable_audit_is_unavailable(
    ctx: _Ctx,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-6: the API cannot return its 404 if the denial record did not persist."""
    _patch_runtime(
        monkeypatch,
        gateway=_SearchThenAnswerGateway(),
        retrieval=_Retrieval(_passage(ctx), allowed_users={ctx.alice.user_id}),
    )
    async with ctx.sessionmaker() as session:
        ledger = session.info["durable_audit_ledger"]
        ledger.fail_with = RuntimeError("audit unavailable")
        service = await _service(ctx, session, principal=ctx.bob)
        with pytest.raises(RuntimeError, match="audit unavailable"):
            await service.run_test(ctx.assistant_id, input_text="hi")


async def test_admin_may_test_any_assistant_in_tenant(
    ctx: _Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tenant admin may preview any assistant (the owner-or-admin rule, matching CRUD)."""
    _patch_runtime(
        monkeypatch,
        gateway=_SearchThenAnswerGateway(),
        retrieval=_Retrieval(_passage(ctx), allowed_users={ctx.alice.user_id}),
    )
    admin = Principal(user_id=uuid.uuid4(), tenant_id=ctx.tenant_a, roles=(Role.ADMIN,))
    async with ctx.sessionmaker() as session:
        service = await _service(ctx, session, principal=admin)
        trace = await service.run_test(ctx.assistant_id, input_text="ok")
        await session.commit()
    assert trace.succeeded is True


# --- INV-6: a test run is audited ------------------------------------------


async def test_test_run_is_audited(ctx: _Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    """INV-6: a test run emits assistant.tested, actor = the caller."""
    _patch_runtime(
        monkeypatch,
        gateway=_SearchThenAnswerGateway(),
        retrieval=_Retrieval(_passage(ctx), allowed_users={ctx.alice.user_id}),
    )
    async with ctx.sessionmaker() as session:
        service = await _service(ctx, session, principal=ctx.alice)
        await service.run_test(ctx.assistant_id, input_text="hi")
        await session.commit()

    async with ctx.sessionmaker() as session:
        recent = await AuditEventRepository(session, ctx.tenant_a).list_recent(limit=100)
    tested = [e for e in recent if e.action == "assistant.tested"]
    assert len(tested) == 1
    assert tested[0].resource_id == str(ctx.assistant_id)
    assert tested[0].actor_id == ctx.alice.user_id
    # #426: the preview's answer transaction rolls back, so it leaves NO
    # accounting behind — a preview is not a tenant answer to bill or meter.
    async with ctx.sessionmaker() as session:
        assert await _count(session, models.LlmUsage, ctx.tenant_a) == 0


# --- #412/#433 blocker regression: the preview must never fan out -----------


class _TwoSearchGateway:
    """Requests TWO searches in one turn, then answers — the fan-out bait."""

    @staticmethod
    def _citation_suffix(messages: list[object]) -> str:
        for message in reversed(messages):
            role = getattr(message, "role", None)
            if getattr(role, "value", None) != "tool":
                continue
            match = re.search(r"\[(S[1-9][0-9]*)\]", str(getattr(message, "content", "")))
            if match is not None:
                return f" [{match.group(1)}]"
        return ""

    async def stream_tools(
        self,
        messages: object,
        *,
        tools: object,
        model: object = None,
        tool_choice: object = None,
        api_key: object = None,
        api_base: object = None,
        tenant_id: object = None,
        user_id: object = None,
        session_id: object = None,
        max_tokens: object = None,
    ) -> AsyncIterator[StreamEvent]:
        msgs = list(messages)  # type: ignore[arg-type]
        has_tool_result = any(getattr(m, "role", None).value == "tool" for m in msgs)
        if tool_choice == "none" or has_tool_result:
            yield StreamEvent(
                text=f"The 2024 standard deduction is $14,600.{self._citation_suffix(msgs)}"
            )
            yield StreamEvent(finish_reason="stop")
        else:
            yield StreamEvent(
                tool_calls=(
                    ToolCall(id="c1", name="search_text", arguments={"query": "a"}),
                    ToolCall(id="c2", name="search_text", arguments={"query": "b"}),
                ),
                finish_reason="tool_calls",
            )


async def test_preview_with_two_reads_stays_on_the_one_rollback_session(
    ctx: _Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#433 round-2 blocker regression: the preview composition routes EVERY
    ``sessionmaker()`` open to ONE shared rollback-only session, so the runtime
    it builds MUST pin ``tool_concurrency=1`` — a fanned-out preview would race
    concurrent call scopes over that single session. A two-read preview turn
    must complete serially: exactly ONE session open (the runtime's own — zero
    call scopes), both searches succeed, and nothing durable persists."""
    captured: dict[str, object] = {}
    opens = {"n": 0}
    retrieval = _Retrieval(_passage(ctx), allowed_users={ctx.alice.user_id})
    real_cls = assistant_test_service.ChatRuntime

    def _factory(**kwargs: object) -> object:
        captured["tool_concurrency"] = kwargs.get("tool_concurrency")
        inner = kwargs["sessionmaker"]

        def counting() -> object:
            opens["n"] += 1
            return inner()  # type: ignore[operator]

        kwargs["sessionmaker"] = counting
        kwargs["gateway"] = _TwoSearchGateway()
        kwargs["retrieval_factory"] = lambda _session: retrieval
        return real_cls(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(assistant_test_service, "ChatRuntime", _factory)

    async with ctx.sessionmaker() as session:
        service = await _service(ctx, session, principal=ctx.alice)
        trace = await service.run_test(ctx.assistant_id, input_text="deduction?")
        await session.commit()

    # The composition pinned the serial path — this is the invariant, not a
    # tunable: fan-out over the shared rollback session would race it.
    assert captured["tool_concurrency"] == 1
    # Exactly one sessionmaker open: the runtime's own. Zero call scopes.
    assert opens["n"] == 1
    # Both reads ran (serially) and succeeded.
    search_calls = [c for c in trace.tool_calls if c["tool"] == "search_text"]
    assert len(search_calls) == 2
    assert all(c["result"] is not None and c["result"]["ok"] is True for c in search_calls)
    assert trace.succeeded is True
    # The preview stayed non-durable: no chat sessions / messages persisted.
    async with ctx.sessionmaker() as session:
        assert await _count(session, models.ChatSession, ctx.tenant_a) == 0
        assert await _count(session, models.Message, ctx.tenant_a) == 0


async def test_preview_stop_cancels_runtime_rolls_back_and_audits(
    ctx: _Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from typing import Any

    entered = asyncio.Event()
    closed = asyncio.Event()
    cancellation = asyncio.Event()

    class ParkedGateway:
        async def stream_tools(self, messages: object, **kwargs: Any) -> AsyncIterator[StreamEvent]:
            try:
                yield StreamEvent(text="Partial preview.")
                entered.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

    _patch_runtime(
        monkeypatch,
        gateway=ParkedGateway(),
        retrieval=_Retrieval(_passage(ctx), allowed_users={ctx.alice.user_id}),
    )
    async with ctx.sessionmaker() as session:
        service = await _service(ctx, session, principal=ctx.alice)
        task = asyncio.create_task(
            service.run_test(ctx.assistant_id, input_text="q", cancellation=cancellation)
        )
        await asyncio.wait_for(entered.wait(), timeout=5)
        cancellation.set()
        trace = await asyncio.wait_for(asyncio.shield(task), timeout=5)
        assert closed.is_set()
        assert trace.succeeded is False
        await session.commit()
    async with ctx.sessionmaker() as session:
        assert await _count(session, models.ChatSession, ctx.tenant_a) == 0
        assert await _count(session, models.Message, ctx.tenant_a) == 0
        assert await _count(session, models.Citation, ctx.tenant_a) == 0
        assert await _count(session, models.Artifact, ctx.tenant_a) == 0
        events = list(
            (
                await session.scalars(
                    select(models.AuditEvent).where(models.AuditEvent.action == "assistant.tested")
                )
            ).all()
        )
        assert len(events) == 1
        assert events[0].event_metadata["outcome"] == "cancelled"
