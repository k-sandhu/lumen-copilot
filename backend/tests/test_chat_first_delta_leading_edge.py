"""Hold a bounded synthesis candidate off the wire until its evidence resolves."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest

from app.domain.llm import StreamEvent, ToolCall
from app.realtime.backplane import InMemoryBackplane
from app.services.prompts.grounded_answer import NO_SOURCES_FALLBACK
from tests.test_chat_runtime import (
    _Ctx,
    _effective_answer,
    _FakeRetrieval,
    _passage,
    _runtime,
    _stored_answer,
    _texts_of,
)
from tests.test_chat_runtime import ctx as _runtime_ctx

ctx = _runtime_ctx

_CLAIM = "The 2024 standard deduction is $14,600."


class _GatedGateway:
    def __init__(self, marker_chunks: tuple[str, ...]) -> None:
        self.prefix_consumed = asyncio.Event()
        self.release = asyncio.Event()
        self._marker_chunks = marker_chunks
        self._used_tool = False

    async def stream_tools(self, messages: object, **kwargs: object) -> AsyncIterator[StreamEvent]:
        if not self._used_tool:
            self._used_tool = True
            yield StreamEvent(
                tool_calls=(ToolCall("search", "search_text", {"query": "deduction"}),),
                finish_reason="tool_calls",
            )
            return
        yield StreamEvent(text=_CLAIM)
        self.prefix_consumed.set()
        await self.release.wait()
        for chunk in self._marker_chunks:
            yield StreamEvent(text=chunk)
        yield StreamEvent(finish_reason="stop")


class _RecordingBackplane(InMemoryBackplane):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict[str, object]] = []

    async def publish(self, stream_id: str, envelope: dict[str, object]) -> None:
        self.events.append(envelope)
        await super().publish(stream_id, envelope)


@pytest.mark.parametrize(
    ("marker_chunks", "expected"),
    [
        ((" [S", "1]"), _CLAIM + " [S1]"),
        ((" [S", "999]"), NO_SOURCES_FALLBACK),
    ],
)
async def test_candidate_prefix_never_streams_ahead_of_a_late_citation(
    ctx: _Ctx, marker_chunks: tuple[str, ...], expected: str
) -> None:
    passage = _passage(ctx.document_id, ctx.chunk_id, "taxes.pdf")
    gateway = _GatedGateway(marker_chunks)
    backplane = _RecordingBackplane()
    runtime = _runtime(
        ctx,
        gateway=gateway,
        retrieval=_FakeRetrieval([passage]),
        backplane=backplane,
        text_coalesce_chars=0,
    )
    task = asyncio.create_task(
        runtime.run(
            stream_id=uuid4().hex,
            session_id=ctx.session_id,
            question="What is the standard deduction?",
            model="test/model",
            history=[],
            collection_ids=None,
        )
    )
    try:
        await asyncio.wait_for(gateway.prefix_consumed.wait(), timeout=60.0)
        assert not _texts_of(backplane.events, "delta")
        assert _CLAIM not in str(backplane.events)
        assert any(event.get("name") == "step" for event in backplane.events)
        assert any(event.get("name") == "tool_result" for event in backplane.events)
        gateway.release.set()
        assert await asyncio.wait_for(task, timeout=10.0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert backplane.events[-1]["type"] == "done"
    assert not any(event.get("name") == "answer_retract" for event in backplane.events)
    assert _effective_answer(backplane.events) == await _stored_answer(ctx) == expected
