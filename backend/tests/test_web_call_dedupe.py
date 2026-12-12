"""Per-answer deduplication contract for the public static web_search tool (#598)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.auth.principal import Principal
from app.core.config import Settings
from app.db import models
from app.db.base import Base
from app.db.repositories import (
    AuditEventRepository,
    TenantRepository,
    ToolInvocationRepository,
    UserRepository,
)
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import Role
from app.domain.llm import ToolCall
from app.domain.tools import RiskTier, ToolHandlerResult
from app.search_web.client import SearxngClient
from app.search_web.service import WebSearchService
from app.services.audit import AuditSink
from app.services.tools import runner as runner_module
from app.services.tools.impls import web_search as web_search_impl
from app.services.tools.runner import ToolRunner
from app.services.tools.types import ToolContext, ToolDefinition

import app.db.models  # noqa: F401  isort: skip


class _World:
    def __init__(self, session: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID) -> None:
        self.session = session
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.principal = Principal(user_id=user_id, tenant_id=tenant_id, roles=(Role.MEMBER,))
        self.context = ToolContext(principal=self.principal, retrieval=object())  # type: ignore[arg-type]


@pytest_asyncio.fixture
async def world() -> AsyncIterator[_World]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
        async with factory() as session:
            tenant = await TenantRepository(session).create(name="Web dedupe test")
            user = await UserRepository(session, tenant.id).create(
                email=f"dedupe-{uuid.uuid4()}@example.test",
                password_hash="x",
                roles=[Role.MEMBER],
            )
            await session.commit()
            yield _World(session, tenant.id, user.id)
    finally:
        await engine.dispose()


# Declared like the real web_search schema: #623 validates closed schemas before execution,
# so an undeclared {"type": "object"} would reject the query/k arguments these tests send.
_QUERY_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1},
        "k": {"type": "integer", "minimum": 1},
    },
    "required": ["query"],
    "additionalProperties": False,
}


def _definition(handler: Any, *, timeout_seconds: float | None = 2.0) -> ToolDefinition:
    """A static registry web_search definition with its governance kept intact."""
    return ToolDefinition(
        name="web_search",
        description="Public web search",
        json_schema=_QUERY_SCHEMA,
        handler=handler,
        risk_tier=RiskTier.T0,
        read_only=True,
        requires_approval=False,
        timeout_seconds=timeout_seconds,
        default_offered=False,
    )


def _patch_web_search(monkeypatch: pytest.MonkeyPatch, definition: ToolDefinition) -> None:
    def get_tool(name: str) -> ToolDefinition:
        if name == "web_search":
            return definition
        from app.services.tools.registry import UnknownToolError

        raise UnknownToolError(name)

    monkeypatch.setattr(runner_module, "get_tool", get_tool)


def _runner(
    world: _World,
    *,
    allowed: frozenset[str] = frozenset({"web_search"}),
    extra_tools: Mapping[str, ToolDefinition] | None = None,
) -> ToolRunner:
    return ToolRunner(
        allowed=allowed,
        invocations=ToolInvocationRepository(world.session, world.tenant_id),
        audit=AuditSink(AuditEventRepository(world.session, world.tenant_id)),
        actor=AuditActor.user(world.user_id),
        request_id="web-dedupe-test",
        source_ip="127.0.0.1",
        session_id=None,
        extra_tools=extra_tools,
    )


def _call(call_id: str, arguments: dict[str, object] | None = None) -> ToolCall:
    return ToolCall(
        id=call_id, name="web_search", arguments=arguments or {"query": "quarterly results", "k": 3}
    )


async def _counts(world: _World) -> tuple[int, int, list[str]]:
    audits = list((await world.session.execute(select(models.AuditEvent))).scalars().all())
    invocations = list((await world.session.execute(select(models.ToolInvocation))).scalars().all())
    return len(invocations), len(audits), [event.action for event in audits]


async def _audit_rows(world: _World) -> list[models.AuditEvent]:
    return list((await world.session.execute(select(models.AuditEvent))).scalars().all())


def _web_handler(
    counter: list[int],
    *,
    entered: asyncio.Event | None = None,
    release: asyncio.Event | None = None,
):
    async def handler(args: dict[str, Any], context: ToolContext) -> ToolHandlerResult:
        counter[0] += 1
        if entered is not None:
            entered.set()
        if release is not None:
            await release.wait()
        return ToolHandlerResult(
            content=f"results for {args['query']}",
            summary="1 public result",
            payload={"query": args["query"], "k": args.get("k"), "execution": counter[0]},
        )

    return handler


async def test_identical_web_searches_coalesce_sequentially_but_keep_per_call_trace(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same canonical args execute once; each caller retains its own result and audit IDs."""
    executions = [0]
    _patch_web_search(monkeypatch, _definition(_web_handler(executions)))
    runner = _runner(world)

    first = await runner.run(
        call=_call("web-call-a", {"query": "  quarterly results  ", "k": 3}),
        context=world.context,
    )
    second = await runner.run(
        call=_call("web-call-b", {"k": 3, "query": "quarterly results"}),
        context=world.context,
    )

    assert executions == [1]
    assert first.ok and second.ok
    assert first.call_id == "web-call-a" and second.call_id == "web-call-b"
    assert first.call_id != second.call_id
    assert first.payload == second.payload
    invocation_count, audit_count, actions = await _counts(world)
    assert invocation_count == 2
    assert audit_count == 4
    assert actions.count(AuditAction.TOOL_INVOKED.value) == 2
    assert actions.count(AuditAction.TOOL_RESULT.value) == 2
    provenance: dict[str, list[dict[str, object]]] = {}
    for event in await _audit_rows(world):
        if event.action in {AuditAction.TOOL_INVOKED.value, AuditAction.TOOL_RESULT.value}:
            metadata = dict(event.event_metadata)
            provenance.setdefault(str(metadata["call_id"]), []).append(metadata)
    assert len(provenance) == 2
    original_id, second_id = sorted(provenance, key=lambda key: provenance[key][0]["ordinal"])
    assert original_id != first.call_id and second_id != second.call_id
    assert uuid.UUID(original_id) and uuid.UUID(second_id)
    assert all(len(records) == 2 for records in provenance.values())
    assert all(
        record["execution_call_id"] == original_id
        for records in provenance.values()
        for record in records
    )
    assert all(record["deduplicated"] is False for record in provenance[original_id])
    assert all(record["deduplicated"] is True for record in provenance[second_id])


async def test_identical_concurrent_web_searches_share_one_execution_and_keep_two_results(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    executions = [0]
    entered = asyncio.Event()
    release = asyncio.Event()
    _patch_web_search(
        monkeypatch, _definition(_web_handler(executions, entered=entered, release=release))
    )
    runner = _runner(world)

    first_task = asyncio.create_task(runner.run(call=_call("parallel-a"), context=world.context))
    await entered.wait()
    second_task = asyncio.create_task(runner.run(call=_call("parallel-b"), context=world.context))
    await asyncio.sleep(0)
    release.set()
    first, second = await asyncio.gather(first_task, second_task)

    assert executions == [1]
    assert first.ok and second.ok
    assert {first.call_id, second.call_id} == {"parallel-a", "parallel-b"}
    assert first.payload == second.payload
    invocation_count, audit_count, actions = await _counts(world)
    assert invocation_count == 2
    assert audit_count == 4
    assert actions.count(AuditAction.TOOL_INVOKED.value) == 2
    assert actions.count(AuditAction.TOOL_RESULT.value) == 2


async def test_same_query_with_different_k_is_a_distinct_web_search(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    executions = [0]
    _patch_web_search(monkeypatch, _definition(_web_handler(executions)))
    runner = _runner(world)

    await runner.run(
        call=_call("k-3", {"query": "Python documentation", "k": 3}), context=world.context
    )
    await runner.run(
        call=_call("k-5", {"query": "Python documentation", "k": 5}), context=world.context
    )

    assert executions == [2]
    invocation_count, audit_count, _ = await _counts(world)
    assert invocation_count == 2
    assert audit_count == 4


async def test_completed_empty_web_result_is_reused_as_a_success(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    executions = [0]

    async def empty_success(args: dict[str, Any], context: ToolContext) -> ToolHandlerResult:
        executions[0] += 1
        return ToolHandlerResult(content="", summary="No public results", payload={"results": []})

    _patch_web_search(monkeypatch, _definition(empty_success))
    runner = _runner(world)
    first = await runner.run(call=_call("empty-a"), context=world.context)
    second = await runner.run(call=_call("empty-b"), context=world.context)

    assert executions == [1]
    assert first.ok and second.ok
    assert first.content == second.content == ""
    assert first.payload == second.payload == {"results": []}
    assert first.call_id == "empty-a" and second.call_id == "empty-b"
    invocation_count, audit_count, _ = await _counts(world)
    assert invocation_count == 2
    assert audit_count == 4


async def test_dynamic_tool_named_web_search_is_never_coalesced(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-run dynamic tools stay outside static public-web coalescing."""
    executions = [0]
    definition = _definition(_web_handler(executions))
    # The dynamic closure wins registry resolution and must not join static cache.
    _patch_web_search(monkeypatch, _definition(_web_handler([0])))
    runner = _runner(world, extra_tools={"web_search": definition})

    first = await runner.run(call=_call("dynamic-a"), context=world.context)
    second = await runner.run(call=_call("dynamic-b"), context=world.context)

    assert executions == [2]
    assert first.ok and second.ok
    assert first.call_id == "dynamic-a" and second.call_id == "dynamic-b"
    invocation_count, audit_count, _ = await _counts(world)
    assert invocation_count == 2
    assert audit_count == 4


async def test_other_static_read_only_tools_are_not_coalesced(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The optimization is scoped to public web_search, not a generic tool cache."""
    executions = [0]
    definition = ToolDefinition(
        name="search_text",
        description="Corpus search",
        json_schema=_QUERY_SCHEMA,
        handler=_web_handler(executions),
        risk_tier=RiskTier.T0,
        read_only=True,
        requires_approval=False,
    )

    def get_tool(name: str) -> ToolDefinition:
        if name == "search_text":
            return definition
        from app.services.tools.registry import UnknownToolError

        raise UnknownToolError(name)

    monkeypatch.setattr(runner_module, "get_tool", get_tool)
    runner = _runner(world, allowed=frozenset({"search_text"}))
    args = {"query": "same corpus query", "k": 3}
    for call_id in ("corpus-a", "corpus-b"):
        await runner.run(
            call=ToolCall(id=call_id, name="search_text", arguments=args),
            context=world.context,
        )

    assert executions == [2]
    invocation_count, audit_count, _ = await _counts(world)
    assert invocation_count == 2
    assert audit_count == 4


async def test_denied_repeated_web_searches_never_reach_handler_or_coalescing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    executions = [0]
    _patch_web_search(monkeypatch, _definition(_web_handler(executions)))
    runner = _runner(world, allowed=frozenset())

    first = await runner.run(call=_call("denied-a"), context=world.context)
    second = await runner.run(call=_call("denied-b"), context=world.context)

    assert executions == [0]
    assert not first.ok and not second.ok
    assert first.call_id == "denied-a" and second.call_id == "denied-b"
    invocation_count, audit_count, actions = await _counts(world)
    assert invocation_count == 2
    assert audit_count == 4
    assert actions.count(AuditAction.TOOL_INVOKED.value) == 2
    assert actions.count(AuditAction.TOOL_RESULT.value) == 2


async def test_web_search_results_are_not_shared_between_answer_runners(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    executions = [0]
    _patch_web_search(monkeypatch, _definition(_web_handler(executions)))

    for call_id in ("answer-one", "answer-two"):
        result = await _runner(world).run(call=_call(call_id), context=world.context)
        assert result.ok and result.call_id == call_id

    assert executions == [2]
    invocation_count, audit_count, _ = await _counts(world)
    assert invocation_count == 2
    assert audit_count == 4


async def test_failed_web_search_is_not_cached_and_next_call_retries(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    executions = [0]

    async def sometimes_fails(args: dict[str, Any], context: ToolContext) -> ToolHandlerResult:
        executions[0] += 1
        if executions[0] == 1:
            raise RuntimeError("transient provider failure")
        return ToolHandlerResult(content="recovered", summary="recovered", payload={"retry": 2})

    _patch_web_search(monkeypatch, _definition(sometimes_fails))
    runner = _runner(world)

    failed = await runner.run(call=_call("attempt-one"), context=world.context)
    succeeded = await runner.run(call=_call("attempt-two"), context=world.context)

    assert executions == [2]
    assert not failed.ok
    assert succeeded.ok and succeeded.content == "recovered"
    assert failed.call_id == "attempt-one" and succeeded.call_id == "attempt-two"
    invocation_count, audit_count, _ = await _counts(world)
    assert invocation_count == 2
    assert audit_count == 4


@pytest.mark.parametrize(
    ("diagnostic", "error"),
    [
        ("timeout", "web_search_timeout"),
        ("Suspended: too many requests", "web_search_rate_limited"),
        ("CAPTCHA", "web_search_blocked"),
        ("access denied", "web_search_blocked"),
        ("HTTP connection error", "web_search_unavailable"),
    ],
)
async def test_upstream_engine_failure_is_not_cached_as_empty_success(
    world: _World, monkeypatch: pytest.MonkeyPatch, diagnostic: str, error: str
) -> None:
    """R1-002: real adapter → service → handler → runner, then identical retry."""
    requests = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(
            200,
            json={
                "results": [],
                "unresponsive_engines": [["private engine", diagnostic]] if requests == 1 else [],
            },
        )

    class AllowLimiter:
        async def try_acquire_async(self, tenant_id: uuid.UUID) -> bool:
            return True

    settings = Settings(_env_file=None, WEB_SEARCH_ENABLED=True)
    monkeypatch.setattr(web_search_impl, "get_settings", lambda: settings)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        service = WebSearchService(
            tenant_id=world.tenant_id,
            client=SearxngClient(
                "https://provider.invalid", timeout_seconds=1, user_agent="test", client=client
            ),
            rate_limiter=AllowLimiter(),
            default_k=3,
            max_k=3,
            fetch_top_n=0,
            user_agent="test",
        )
        monkeypatch.setattr(web_search_impl, "build_web_search_service", lambda *a, **kw: service)
        runner = _runner(world)
        failed = await runner.run(call=_call("upstream-failure"), context=world.context)
        retry = await runner.run(call=_call("retry"), context=world.context)
        reused = await runner.run(call=_call("reuse-empty"), context=world.context)

    assert not failed.ok and failed.error == error
    assert "private engine" not in str(failed)
    assert diagnostic not in failed.content
    assert requests == 2, "upstream failure must retry; genuine empty success must coalesce"
    assert retry.ok and retry.payload["reason"] == "provider_empty"
    assert reused.ok and reused.summary.startswith("Reused identical web search:")
    invocation_count, audit_count, _ = await _counts(world)
    assert (invocation_count, audit_count) == (3, 6)
    events = list((await world.session.execute(select(models.AuditEvent))).scalars())
    result_events = [e for e in events if e.action == AuditAction.TOOL_RESULT.value]
    correlation_ids = [event.event_metadata["call_id"] for event in result_events]
    assert [event.event_metadata["execution_call_id"] for event in result_events] == [
        correlation_ids[0],
        correlation_ids[1],
        correlation_ids[1],
    ]


async def test_cancelling_web_search_releases_producer_and_leaves_no_background_tasks(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    executions = [0]
    entered = asyncio.Event()
    release = asyncio.Event()

    async def cancellable(args: dict[str, Any], context: ToolContext) -> ToolHandlerResult:
        executions[0] += 1
        entered.set()
        await release.wait()
        return ToolHandlerResult(content="done", payload={"ok": True})

    _patch_web_search(monkeypatch, _definition(cancellable, timeout_seconds=None))
    runner = _runner(world)
    before = asyncio.all_tasks()
    producer = asyncio.create_task(runner.run(call=_call("cancel-me"), context=world.context))
    await entered.wait()
    producer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await producer

    pending_created = {
        task
        for task in asyncio.all_tasks()
        if task not in before and task is not asyncio.current_task() and not task.done()
    }
    assert pending_created == set(), f"dedupe left background tasks alive: {pending_created!r}"

    # Retrying on the same per-answer runner must not find the cancelled producer
    # entry; a new provider execution can finish normally.
    release.set()
    retry = await asyncio.wait_for(
        runner.run(call=_call("retry-after-cancel"), context=world.context), timeout=1.0
    )
    assert retry.ok and retry.call_id == "retry-after-cancel"
    assert executions == [2]


async def test_cancelled_web_search_consumer_does_not_cancel_shared_waiter(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One cancelled call gets its own cancellation trace; a peer can use the result."""
    executions = [0]
    entered = asyncio.Event()
    release = asyncio.Event()
    _patch_web_search(
        monkeypatch, _definition(_web_handler(executions, entered=entered, release=release))
    )
    runner = _runner(world)

    first_task = asyncio.create_task(
        runner.run(call=_call("cancelled-consumer"), context=world.context)
    )
    await entered.wait()
    second_task = asyncio.create_task(
        runner.run(call=_call("surviving-consumer"), context=world.context)
    )
    await asyncio.sleep(0)
    first_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_task

    release.set()
    surviving = await asyncio.wait_for(second_task, timeout=1.0)
    assert surviving.ok and surviving.call_id == "surviving-consumer"
    assert executions == [1]
    invocation_count, audit_count, actions = await _counts(world)
    assert invocation_count == 2
    assert audit_count == 4
    assert actions.count(AuditAction.TOOL_INVOKED.value) == 2
    assert actions.count(AuditAction.TOOL_RESULT.value) == 2


async def test_private_queries_are_denied_before_coalescing_with_safe_audit(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    executions = [0]
    _patch_web_search(monkeypatch, _definition(_web_handler(executions)))
    runner = _runner(world)
    private = [
        "password = fixture-private-key official documentation",
        "Oficial informe SSN 000-00-0000",
        'Public news "Oriole hidden launch plan"',
    ]
    outcomes = await asyncio.gather(
        *(
            runner.run(call=_call(f"{query}-synthetic-id", {"query": query}), context=world.context)
            for query in private
        )
    )
    assert executions == [0]
    assert [outcome.error for outcome in outcomes] == [
        "web_search_privacy_refine",
        "web_search_privacy_refine",
        "web_search_privacy_exhausted",
    ]
    public = await runner.run(
        call=_call("legitimate-query", {"query": "public financial regulations"}),
        context=world.context,
    )
    assert public.error == "web_search_privacy_exhausted"
    assert not runner._web_executions
    rows = await _audit_rows(world)
    assert len(rows) == 8
    serialized = str([row.event_metadata for row in rows])
    for query, outcome in zip(private, outcomes, strict=True):
        assert query not in serialized
        assert query not in outcome.content
        assert query not in outcome.summary
    assert all(row.outcome == "denied" for row in rows)
    assert len({row.event_metadata["args_hash"] for row in rows}) == 1
    assert all(row.event_metadata.get("denied_reason") for row in rows)


async def test_private_document_name_blocks_reuse_even_after_a_public_candidate_was_cached(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    executions = [0]
    _patch_web_search(monkeypatch, _definition(_web_handler(executions)))
    runner = _runner(world)
    args = {"query": "Oriole public documentation"}
    assert (await runner.run(call=_call("first", args), context=world.context)).ok
    runner.remember_private_material("Oriole.md", name=True)
    repeat = await runner.run(call=_call("blocked", args), context=world.context)
    assert repeat.error == "web_search_privacy_refine"
    assert repeat.denied_reason == "web_privacy_private_context"
    assert "Oriole" not in repeat.content
    assert executions == [1]
    blocked = (await _audit_rows(world))[-1]
    assert "execution_call_id" not in blocked.event_metadata


async def test_refined_query_preserves_public_evidence_and_citation(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    query = "public transit accessibility regulations"
    citation = "https://example.org/accessible-transit"
    seen = []

    async def fixture_http(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params["q"])
        return httpx.Response(
            200,
            json={
                "results": [
                    {"url": citation, "title": "Access rules", "content": "Ramps are required."}
                ],
            },
        )

    class AllowLimiter:
        async def try_acquire_async(self, _tenant_id) -> bool:
            return True

    monkeypatch.setattr(
        web_search_impl,
        "get_settings",
        lambda: Settings(WEB_SEARCH_ENABLED=True),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(fixture_http)) as client:
        service = WebSearchService(
            tenant_id=world.tenant_id,
            client=SearxngClient(
                "https://search.fixture", timeout_seconds=1, user_agent="fixture", client=client
            ),
            rate_limiter=AllowLimiter(),
            default_k=3,
            max_k=3,
            fetch_top_n=0,
            user_agent="fixture",
        )
        monkeypatch.setattr(web_search_impl, "build_web_search_service", lambda *a, **kw: service)
        runner = _runner(world)
        denied = await runner.run(
            call=_call(
                "initial", {"query": "client matter docket 000-00-0000 transit regulations"}
            ),
            context=world.context,
        )
        assert denied.error == "web_search_privacy_refine"
        approved = await runner.run(call=_call("refined", {"query": query}), context=world.context)
    assert seen == [query]
    assert approved.ok and "Ramps are required." in approved.content
    assert approved.payload["results"][0]["url"] == citation
    assert approved.payload["sourceType"] == "web"
