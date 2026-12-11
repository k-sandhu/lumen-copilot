"""Tool-schema metaschema validation runs once per schema, not per turn (#851).

Every model turn projects every advertised tool several times: assembly, refit,
the pre-dispatch estimate and the gateway payload. Every executed call also
validates its arguments. ``Draft202012Validator.check_schema`` costs milliseconds
per schema, so re-running it on each projection put tens of milliseconds per
projection on the grounded-chat time-to-first-token path (#802). These tests pin
three things. The verdict is computed once per distinct schema content. It is
still correct: invalid schemas are excluded, a schema mutated in place is
re-checked, and a non-JSON schema is never aliased. A warm grounded answer does
no metaschema validation at all.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from app.domain import tool_schema
from app.domain.llm import StreamEvent, ToolCall, ToolSpec
from app.domain.tool_schema import metaschema_valid, schema_error, validate_arguments
from app.llm.tool_wire import wire_tools
from app.realtime.backplane import InMemoryBackplane
from app.services.tools.registry import default_allowlist, tool_specs
from tests.test_chat_runtime import (
    _Ctx,
    _drain,
    _FakeRetrieval,
    _passage,
    _runtime,
    _ScriptedGateway,
)
from tests.test_chat_runtime import ctx as _runtime_ctx

ctx = _runtime_ctx


@pytest.fixture
def check_calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[object]]:
    """Count real metaschema validations, starting from a cold memo."""
    calls: list[object] = []
    original = Draft202012Validator.check_schema

    def _counting(schema: object, *args: Any, **kwargs: Any) -> None:
        calls.append(schema)
        original(schema, *args, **kwargs)

    tool_schema._metaschema_valid_json.cache_clear()
    monkeypatch.setattr(tool_schema.Draft202012Validator, "check_schema", _counting)
    yield calls
    tool_schema._metaschema_valid_json.cache_clear()


def test_repeated_projection_validates_each_schema_once(check_calls: list[object]) -> None:
    specs = tool_specs(default_allowlist())
    assert specs, "the default allow-list advertises tools"

    first = wire_tools(specs)
    assert len(check_calls) == len(specs)
    # Before #851 each projection re-validated every schema (3 x len(specs)).
    second = wire_tools(specs)
    third = wire_tools(specs)
    assert len(check_calls) == len(specs)
    # The projected payload is unchanged by the memo.
    assert first == second == third


def test_invalid_schema_is_still_excluded_on_every_projection(check_calls: list[object]) -> None:
    bad = ToolSpec(
        name="broken",
        description="broken",
        parameters={"type": "object", "properties": {"q": {"type": "string"}}, "required": None},
    )
    good = ToolSpec(name="valid", description="valid", parameters={"type": "object"})
    for _ in range(3):
        assert [tool["function"]["name"] for tool in wire_tools([bad, good])] == ["valid"]
    assert len(check_calls) == 2  # one verdict per distinct schema
    assert schema_error(bad.parameters) is not None


def test_schema_mutated_in_place_is_validated_again(check_calls: list[object]) -> None:
    schema: dict[str, Any] = {"type": "object", "properties": {"q": {"type": "string"}}}
    assert schema_error(schema) is None
    # Same dict object, different content: the memo keys on content, not identity.
    schema["properties"]["q"]["type"] = 5
    assert schema_error(schema) is not None
    schema["properties"]["q"]["type"] = "string"
    assert schema_error(schema) is None
    assert len(check_calls) == 2  # the restored content reuses the first verdict


def test_schema_without_lossless_json_form_is_never_cached(check_calls: list[object]) -> None:
    # json.dumps silently turns this tuple into the VALID list ["q"], but the
    # validator rejects the tuple itself. Sharing the list's cached verdict would
    # flip the outcome, so a schema without a lossless JSON form is validated
    # directly every time.
    alias: dict[str, Any] = {"type": "object", "required": ["q"]}
    tuple_schema: dict[str, Any] = {"type": "object", "required": ("q",)}
    assert metaschema_valid(alias) is True
    for _ in range(2):
        assert metaschema_valid(tuple_schema) is False
        assert schema_error(tuple_schema) is not None
    assert metaschema_valid(alias) is True
    assert len(check_calls) == 5  # alias once (cached); the tuple on all 4 checks


def test_argument_validation_reuses_the_verdicts(check_calls: list[object]) -> None:
    spec = next(s for s in tool_specs(default_allowlist()) if s.name == "search_passages")
    for _ in range(3):
        assert validate_arguments({"query": "deduction"}, spec.parameters) is None
        assert validate_arguments({"query": 5}, spec.parameters) is not None
    # One verdict per distinct form (the raw schema and its closed projection,
    # identical when the registry schema is already closed). Before #851 this
    # was 2 per call, 12 here.
    assert 1 <= len(check_calls) <= 2


async def _grounded_answer(ctx: _Ctx) -> None:
    passage = _passage(ctx.document_id, ctx.chunk_id, "taxes.pdf")
    gateway = _ScriptedGateway(
        [
            [
                StreamEvent(
                    tool_calls=(
                        ToolCall(id="c1", name="search_passages", arguments={"query": "deduction"}),
                    ),
                    finish_reason="tool_calls",
                )
            ],
            [StreamEvent(text="It is $14,600 [S1]."), StreamEvent(finish_reason="stop")],
        ]
    )
    backplane = InMemoryBackplane()
    stream_id = uuid.uuid4().hex
    import asyncio

    consumer = asyncio.create_task(_drain(backplane, stream_id))
    await asyncio.sleep(0)
    runtime = _runtime(
        ctx, gateway=gateway, retrieval=_FakeRetrieval([passage]), backplane=backplane
    )
    await runtime.run(
        stream_id=stream_id,
        session_id=ctx.session_id,
        question="What is the 2024 standard deduction?",
        model="openrouter/inclusionai/ling-3.0-flash",
        history=[],
        collection_ids=None,
    )
    envs = await asyncio.wait_for(consumer, timeout=5.0)
    assert envs[-1]["type"] == "done"
    assert any(e["type"] == "delta" for e in envs)


async def test_warm_grounded_answer_does_no_metaschema_validation(
    ctx: _Ctx, check_calls: list[object]
) -> None:
    """A search-then-answer run used to re-validate every advertised schema at
    assembly, at each turn's refit and estimate, and in each tool call's argument
    checks: 28 ``check_schema`` calls offline, plus 2 projections per real gateway
    dispatch. With the memo the first answer validates each distinct schema once
    and a later answer validates nothing."""
    await _grounded_answer(ctx)
    cold = len(check_calls)
    advertised = len(tool_specs(default_allowlist()))
    # Each advertised schema once, plus the executed tool's closed projection.
    assert cold <= advertised + 1

    check_calls.clear()
    await _grounded_answer(ctx)
    assert check_calls == []


def test_memoized_projection_is_faster_than_cold_validation(check_calls: list[object]) -> None:
    """Micro-measurement behind the #851 estimate. A loose ratio keeps it robust
    on a loaded CI box."""
    specs = tool_specs(default_allowlist())
    started = time.perf_counter()
    wire_tools(specs)
    cold = time.perf_counter() - started
    started = time.perf_counter()
    for _ in range(5):
        wire_tools(specs)
    warm = (time.perf_counter() - started) / 5
    assert warm < cold
