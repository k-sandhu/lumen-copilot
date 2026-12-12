"""Offline eval run — the golden set scored deterministically in CI (#29).

Drives the **whole** golden Q/A-with-source set through the real chat runtime
with a faked grounded gateway and the deterministic permission-filtered
retrieval, then asserts the aggregate metrics clear the (perfect) offline
thresholds. This is the CI-exercised proof that the harness works and that the
loop, on a known corpus, is grounded + correctly cited (ADR-0003 §9).

It also asserts the two quality negatives end-to-end (not just at the metric
level): the honest-refusal question yields a zero-citation refusal, and a
deliberately ungrounded answer is caught by the aggregate gate.

No key, no Postgres, no Redis — in-memory SQLite + in-memory backplane.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Literal
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.auth.principal import Principal
from app.core.errors import DependencyError
from app.db.repositories import (
    ChatSessionRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.entities import Role
from app.domain.llm import StreamEvent
from tests._db_helpers import copy_sqlite_schema
from tests.eval.golden import GOLDEN_DOCUMENTS, GOLDEN_QUESTIONS, GoldenQuestion
from tests.eval.harness import answer_question, grounded_gateway, run_eval, seed_corpus
from tests.eval.scoring import Thresholds, aggregate, assert_meets, score_item
from tests.eval.support import DeterministicEmbedder, OfflineRetrieval

import app.db.models  # noqa: F401  isort: skip

_MODEL = "anthropic/claude-opus-4.8"
_REFUSAL = "I couldn't find anything in your sources that answers that."


class _EvalCtx:
    def __init__(
        self,
        *,
        sessionmaker: async_sessionmaker[AsyncSession],
        retrieval_session: AsyncSession,
        principal: Principal,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.retrieval_session = retrieval_session
        self.principal = principal


@pytest_asyncio.fixture
async def eval_ctx() -> AsyncIterator[_EvalCtx]:
    """A seeded in-memory DB: one tenant + user owning the whole golden corpus.

    Also yields a single managed read session for the offline retrieval (closed in
    teardown), so no session is leaked and the ``filterwarnings = error`` gate
    stays clean.
    """
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        embedder = DeterministicEmbedder()
        async with factory() as seed:
            tenant = await TenantRepository(seed).create(name="Acme")
            user = await UserRepository(seed, tenant.id).create(
                email="kw@acme.test", password_hash="x", roles=[Role.MEMBER]
            )
            await seed_corpus(
                seed,
                tenant_id=tenant.id,
                owner_id=user.id,
                documents=GOLDEN_DOCUMENTS,
                embed=embedder.embed,
            )
            await seed.commit()
            principal = Principal(user_id=user.id, tenant_id=tenant.id, roles=(Role.MEMBER,))
        async with factory() as retrieval_session:
            yield _EvalCtx(
                sessionmaker=factory,
                retrieval_session=retrieval_session,
                principal=principal,
            )
    finally:
        await engine.dispose()


def _session_factory(ctx: _EvalCtx) -> Callable[[], Awaitable[uuid.UUID]]:
    async def _new_session_id() -> uuid.UUID:
        async with ctx.sessionmaker() as session:
            row = await ChatSessionRepository(session, ctx.principal.tenant_id).create(
                owner_id=ctx.principal.user_id, model=_MODEL, title="eval"
            )
            await session.commit()
            return row.id

    return _new_session_id


def _retrieval(ctx: _EvalCtx) -> OfflineRetrieval:
    return OfflineRetrieval(ctx.retrieval_session, embedder=DeterministicEmbedder())


async def test_offline_eval_meets_thresholds(eval_ctx: _EvalCtx) -> None:
    """The full golden set scores at the offline (perfect) bar — the harness proof."""
    score = await run_eval(
        sessionmaker=eval_ctx.sessionmaker,
        retrieval=_retrieval(eval_ctx),
        gateway=grounded_gateway(refusal_text=_REFUSAL),
        principal=eval_ctx.principal,
        new_session_id=_session_factory(eval_ctx),
        model=_MODEL,
        refusal_text=_REFUSAL,
    )
    # Every metric must be perfect on the deterministic corpus.
    assert_meets(score, Thresholds())
    assert score.accounting is not None
    assert score.accounting["overall"]["requested"] == len(GOLDEN_QUESTIONS)
    assert score.accounting["overall"]["attempted"] == len(GOLDEN_QUESTIONS)
    assert score.accounting["overall"]["complete_coverage"]
    assert score.groundedness == 1.0, score.summary()
    assert score.citation_correctness == 1.0, score.summary()
    assert score.retrieval_recall == 1.0, score.summary()


async def test_offline_eval_refusal_item_has_zero_citations(eval_ctx: _EvalCtx) -> None:
    """The unanswerable question yields a grounded, zero-citation refusal (AC-3)."""
    unanswerable: GoldenQuestion = next(q for q in GOLDEN_QUESTIONS if not q.is_answerable)
    new_session_id = _session_factory(eval_ctx)
    session_id = await new_session_id()
    observed = await answer_question(
        sessionmaker=eval_ctx.sessionmaker,
        retrieval=_retrieval(eval_ctx),
        gateway=grounded_gateway(refusal_text=_REFUSAL),
        principal=eval_ctx.principal,
        session_id=session_id,
        question=unanswerable,
        model=_MODEL,
        refusal_text=_REFUSAL,
    )
    assert observed.citations == ()
    item = score_item(unanswerable, observed)
    assert item.grounded is True
    assert item.citation_correct is True


@pytest.mark.parametrize(
    ("failure", "outcome"), [(RuntimeError, "failed"), (TimeoutError, "timed_out")]
)
async def test_runtime_failure_cannot_be_scored_as_a_correct_refusal(
    eval_ctx: _EvalCtx, failure: type[Exception], outcome: Literal["failed", "timed_out"]
) -> None:
    class FailedGateway:
        async def stream_tools(self, *args: object, **kwargs: object) -> AsyncIterator[StreamEvent]:
            yield StreamEvent()
            raise failure("synthetic provider failure")

    question = next(q for q in GOLDEN_QUESTIONS if not q.is_answerable)
    score = await run_eval(
        sessionmaker=eval_ctx.sessionmaker,
        retrieval=_retrieval(eval_ctx),
        gateway=FailedGateway(),
        principal=eval_ctx.principal,
        new_session_id=_session_factory(eval_ctx),
        model=_MODEL,
        refusal_text=_REFUSAL,
        questions=(question,),
    )
    assert not score.items[0].grounded
    assert not score.items[0].citation_correct
    assert score.accounting is not None
    assert score.accounting["overall"][outcome] == 1
    assert score.accounting["overall"]["success"]["value"] == 0


@pytest.mark.parametrize(
    ("stage", "failure", "expected"),
    [
        ("session", RuntimeError, "unrun"),
        ("search", TimeoutError, "timed_out"),
        ("search", RuntimeError, "failed"),
        ("search", DependencyError, "failed"),
        ("search", httpx.ReadTimeout, "timed_out"),
        ("readback", TimeoutError, "timed_out"),
    ],
)
async def test_golden_case_error_keeps_the_ledger(
    eval_ctx: _EvalCtx,
    stage: str,
    failure: type[Exception],
    expected: str,
) -> None:
    from app.db.repositories import CitationRepository

    questions = [q for q in GOLDEN_QUESTIONS if q.is_answerable][:3]
    retrieval = _retrieval(eval_ctx)
    factory = _session_factory(eval_ctx)
    calls = 0

    fault = pytest.MonkeyPatch()

    async def new_session() -> uuid.UUID:
        nonlocal calls
        fault.undo()
        calls += 1
        if calls != 2:
            return await factory()
        if stage == "session":
            raise failure("session setup")
        if stage == "search":
            error = failure("probe")
            if isinstance(error, httpx.ReadTimeout):
                # The real search store wraps transport errors.
                wrapped = DependencyError("Search unavailable")
                wrapped.__cause__ = error
                error = wrapped
            fault.setattr(retrieval, "search_text", AsyncMock(side_effect=error))
        else:
            fault.setattr(
                CitationRepository,
                "list_for_message_hydrated",
                AsyncMock(side_effect=failure("read-back")),
            )
        return await factory()

    try:
        score = await run_eval(
            sessionmaker=eval_ctx.sessionmaker,
            retrieval=retrieval,
            gateway=grounded_gateway(refusal_text=_REFUSAL),
            principal=eval_ctx.principal,
            new_session_id=new_session,
            model=_MODEL,
            questions=questions,
        )
    finally:
        fault.undo()
    assert score.accounting is not None
    assert [row["status"] for row in score.accounting["cases"]] == [
        "completed",
        expected,
        "completed",
    ]
    counts = score.accounting["overall"]
    assert counts["attempted"] == (2 if stage == "session" else 3)
    assert counts["successful"] == 2
    if stage == "session":
        with pytest.raises(AssertionError, match="incomplete"):
            assert_meets(score, Thresholds())
    else:
        assert score.items[1].retrieval_status == ("completed" if stage == "readback" else expected)
        assert score.items[1].retrieved == (stage == "readback")


async def test_truncated_refusal_is_an_unsuccessful_execution(eval_ctx: _EvalCtx) -> None:
    class TruncatedGateway:
        async def stream_tools(self, *args: object, **kwargs: object) -> AsyncIterator[StreamEvent]:
            yield StreamEvent(text=_REFUSAL)
            yield StreamEvent(finish_reason="length")

    question = next(q for q in GOLDEN_QUESTIONS if not q.is_answerable)
    observed = await answer_question(
        sessionmaker=eval_ctx.sessionmaker,
        retrieval=_retrieval(eval_ctx),
        gateway=TruncatedGateway(),
        principal=eval_ctx.principal,
        session_id=await _session_factory(eval_ctx)(),
        question=question,
        model=_MODEL,
        refusal_text=_REFUSAL,
    )
    assert observed.execution_status == "failed"
    assert not score_item(question, observed).citation_correct


async def test_empty_golden_selection_cannot_pass(eval_ctx: _EvalCtx) -> None:
    with pytest.raises(AssertionError, match="empty"):
        assert_meets(aggregate([]), Thresholds())
    with pytest.raises(ValueError, match="at least one"):
        await run_eval(
            sessionmaker=eval_ctx.sessionmaker,
            retrieval=_retrieval(eval_ctx),
            gateway=grounded_gateway(refusal_text=_REFUSAL),
            principal=eval_ctx.principal,
            new_session_id=_session_factory(eval_ctx),
            model=_MODEL,
            questions=(),
        )


async def test_offline_eval_catches_an_ungrounded_answer(eval_ctx: _EvalCtx) -> None:
    """A deliberately ungrounded gateway (asserts a fact, never searches) FAILS.

    Proves the gate has teeth: a model that answers from "prior knowledge"
    without retrieving — so the runtime attaches no citation — drops groundedness
    below the threshold and ``assert_meets`` raises.
    """

    class _UngroundedGateway:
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
            # Never calls a tool; just asserts a fact → zero citations → ungrounded.
            yield StreamEvent(text="The standard deduction is $14,600.")
            yield StreamEvent(finish_reason="stop")

    score = await run_eval(
        sessionmaker=eval_ctx.sessionmaker,
        retrieval=_retrieval(eval_ctx),
        gateway=_UngroundedGateway(),
        principal=eval_ctx.principal,
        new_session_id=_session_factory(eval_ctx),
        model=_MODEL,
        questions=[q for q in GOLDEN_QUESTIONS if q.is_answerable],
    )
    # Answerable questions answered with no citations → groundedness collapses.
    assert score.groundedness < 1.0
    with pytest.raises(AssertionError, match="groundedness"):
        assert_meets(score, Thresholds())
