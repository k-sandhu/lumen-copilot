"""The database planner performs one private, governed model turn."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.auth.principal import Principal
from app.core.errors import AppError, ValidationError
from app.domain.direct_query import Column, ColumnType
from app.domain.entities import Role, TenantToolPolicy
from app.domain.llm import StreamEvent, ToolCall
from app.observability import telemetry
from app.observability.llm import LlmCall
from app.services import database_planner as planner
from app.services.tools.registry import default_allowlist, has_tool, tool_specs
from tests.test_observability import _all_attribute_text, _configure, _settings

_TOOL = "draft_database_query"
_TENANT = UUID(int=15)
_USER = UUID(int=16)
_QUESTION = "Private question about the finance workbook"
_SQL = "SELECT amount FROM orders WHERE amount > :minimum"
_PARAMETER = "6312345.67890"
_COLUMNS = (Column("amount", "private_internal_name", ColumnType.DECIMAL, filterable=True),)


def _draft(**override):
    fields = {"statement": _SQL, "parameters_json": '{"minimum":"' + _PARAMETER + '"}'}
    return ToolCall(id="prepared", name=_TOOL, arguments={**fields, **override})


class StubGateway:
    def __init__(self):
        self.calls = []
        self.started = asyncio.Event()
        self.hold = False
        self.closed = False
        self.failure = None
        self.events = [StreamEvent(tool_calls=(_draft(),), finish_reason="tool_calls")]

    async def stream_tools(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        span = LlmCall(
            method="stream_tools", model=kwargs["model"], messages=messages, tools=kwargs["tools"]
        )
        self.started.set()
        try:
            if self.hold:
                await asyncio.Event().wait()
            if self.failure is not None:
                raise self.failure
            for event in self.events:
                yield event
            span.succeed(content="private model narration", tool_calls=self.events[-1].tool_calls)
        finally:
            span.abandon()
            self.closed = True


@pytest.fixture
def stub(monkeypatch):
    gateway = StubGateway()

    class Policies:
        override = None
        lookups = []

        def __init__(self, session, tenant_id):
            self.tenant_id = tenant_id

        async def get_by_tool(self, name):
            self.lookups.append((self.tenant_id, name))
            return self.override

    monkeypatch.setattr(planner, "LLMGateway", lambda settings: gateway)
    monkeypatch.setattr(planner, "TenantToolPolicyRepository", Policies)
    return gateway, Policies


async def _plan(settings=None):
    return await planner.plan_database_query(
        principal=Principal(_USER, _TENANT, (Role.MEMBER,)),
        session=None,
        settings=settings or _settings(),
        question=_QUESTION,
        connection="private_warehouse",
        view="orders",
        columns=_COLUMNS,
    )


async def test_one_call_uses_the_configured_model_and_only_public_schema(stub):
    gateway, policies = stub
    settings = _settings()
    assert await _plan(settings) == (_SQL, {"minimum": _PARAMETER})
    assert gateway.closed and len(gateway.calls) == 1
    assert policies.lookups == [(_TENANT, _TOOL)]
    messages, kwargs = gateway.calls[0]
    assert kwargs["model"] == next(
        item.id for item in settings.chat_model_registry if item.is_default
    )
    assert kwargs["tool_choice"] == "auto"
    assert len(kwargs["tools"]) == 1 and kwargs["tools"][0].name == _TOOL
    assert not {"tenant_id", "user_id", "session_id"} & kwargs.keys()
    assert len(messages) == 2 and messages[1].content == _QUESTION
    assert "orders" in messages[0].content and "amount" in messages[0].content
    assert "private_internal_name" not in str(messages)
    assert "private_warehouse" not in str(messages)
    assert not has_tool(_TOOL)
    assert _TOOL not in default_allowlist()
    assert tool_specs({_TOOL}) == ()


@pytest.mark.parametrize("enabled,approval", [(False, False), (True, True)])
async def test_tenant_policy_denies_model_dispatch(stub, enabled, approval):
    gateway, policies = stub
    when = datetime.now(UTC)
    policies.override = TenantToolPolicy(
        UUID(int=17), _TENANT, _TOOL, enabled, approval, None, when, when
    )
    with pytest.raises(AppError) as exc:
        await _plan()
    assert exc.value.status == 403 and not gateway.calls


async def test_missing_curated_default_denies_dispatch(stub):
    gateway, _ = stub
    settings = _settings().model_copy(update={"chat_model_registry": ()})
    with pytest.raises(AppError) as exc:
        await _plan(settings)
    assert exc.value.status == 503 and not gateway.calls


@pytest.mark.parametrize(
    "event",
    [
        StreamEvent(finish_reason="stop"),
        StreamEvent(finish_reason="length", tool_calls=(_draft(),)),
        StreamEvent(finish_reason="tool_calls", tool_calls=(_draft(), _draft())),
        StreamEvent(finish_reason="tool_calls", tool_calls=(_draft(connection="evil"),)),
        StreamEvent(
            finish_reason="tool_calls", tool_calls=(_draft(parameters_json='{"Start": 1}'),)
        ),
        StreamEvent(
            finish_reason="tool_calls", tool_calls=(_draft(parameters_json='{"x": 1, "x": 2}'),)
        ),
        StreamEvent(
            finish_reason="tool_calls",
            tool_calls=(_draft(parameters_json='{"x": 9007199254740992}'),),
        ),
        StreamEvent(finish_reason="tool_calls", tool_calls=(_draft(parameters_json='{"x": [1]}'),)),
    ],
)
async def test_malformed_tool_result_cannot_be_used_as_a_draft(stub, event):
    gateway, _ = stub
    gateway.events = [event]
    with pytest.raises(AppError) as exc:
        await _plan()
    assert exc.value.status == 422
    assert _SQL not in str(exc.value) and _PARAMETER not in str(exc.value)
    assert gateway.closed and len(gateway.calls) == 1


async def test_planning_cancellation_quiesces_the_stream(stub):
    gateway, _ = stub
    gateway.hold = True
    task = asyncio.create_task(_plan())
    await asyncio.wait_for(gateway.started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gateway.closed


async def test_planning_trace_omits_content_even_with_capture_enabled(stub):
    observability = _configure(TELEMETRY_CAPTURE_CONTENT="true")
    try:
        assert telemetry.capture_content()
        await _plan()
        assert telemetry.capture_content()
        exported = _all_attribute_text(observability.spans)
        assert not observability.named("llm.stream_tools")
        assert all(value not in exported for value in (_SQL, _PARAMETER, _QUESTION, "narration"))
        assert len(observability.metric_points("gen_ai.client.operation.duration")) == 1
    finally:
        telemetry.shutdown_telemetry()


@pytest.mark.parametrize("error_type", [RuntimeError, ValidationError])
async def test_provider_exception_maps_to_safe_dependency_error(stub, error_type):
    gateway, _ = stub
    gateway.failure = error_type(_QUESTION)
    with pytest.raises(AppError) as exc:
        await _plan()
    assert exc.value.status == 503 and _QUESTION not in str(exc.value)
    assert gateway.closed


async def test_distinct_tool_events_cannot_replace_the_first_draft(stub):
    gateway, _ = stub
    gateway.events = [
        StreamEvent(tool_calls=(_draft(),)),
        StreamEvent(
            tool_calls=(_draft(statement="SELECT amount FROM orders"),), finish_reason="tool_calls"
        ),
    ]
    with pytest.raises(AppError) as exc:
        await _plan()
    assert exc.value.status == 422 and gateway.closed
