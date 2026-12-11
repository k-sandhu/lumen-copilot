"""After a tool round, the first visible answer text is published at once (#846).

The #487 coalescer buffered the first answer chunk of a turn until its 160-character
budget or 40 ms deadline fired. On the grounded path (search, then answer) that
wait added the full deadline to every answer's time to first answer token, the
#802 metric. These tests pin the leading-edge flush with the same deterministic
seams as the #487 suite: an injected constant clock and a flush timer that never
fires, with no real sleeps.

* after a tool round, the synthesis turn's first visible chunk reaches the wire
  before the provider sends its next chunk, without the timer;
* later chunks still coalesce, and the text stays byte-identical to what is
  stored (#148);
* whitespace-only leading chunks do not trigger the flush;
* the opening tool-selection turn keeps the deadline as its classification
  debounce, so short narration followed by a tool call is still discarded
  silently rather than flashed and retracted.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import cast

from app.domain.llm import StreamEvent, ToolCall
from app.realtime.backplane import InMemoryBackplane
from tests.test_chat_runtime import (
    _Ctx,
    _effective_answer,
    _FakeRetrieval,
    _passage,
    _run_coalesced,
    _runtime,
    _ScriptedGateway,
    _stored_answer,
    _texts_of,
)
from tests.test_chat_runtime import ctx as _runtime_ctx

ctx = _runtime_ctx

_SEARCH = StreamEvent(
    tool_calls=(ToolCall(id="c1", name="search_text", arguments={"query": "deduction"}),),
    finish_reason="tool_calls",
)


async def _never_fires(_delay: float) -> None:
    """A coalesce flush timer that never elapses: only a leading-edge flush (or
    the character budget / a pre-envelope flush) can put text on the wire."""
    await asyncio.Event().wait()


class _SearchThenGatedAnswer(_ScriptedGateway):
    """Turn 1 calls a tool, optionally after ``narration``. Turn 2 streams
    ``first`` and withholds the rest until the test releases it.

    The release happens when the consumer OBSERVES ``first`` on the wire. Before
    #846, with a constant clock and a non-firing timer, ``first`` sat in the
    buffer until the next chunk arrived. That chunk is gated on ``first`` being
    seen, so the run deadlocked. ``answer_started`` lets the test bound only that
    window: a cold first turn can block the loop on lazy imports for many
    seconds on a loaded machine, and that must not count against the guard.
    """

    def __init__(
        self, first: str, rest: list[str], release: asyncio.Event, narration: str = ""
    ) -> None:
        super().__init__([[StreamEvent(finish_reason="stop")]])  # unused
        self._first = first
        self._rest = rest
        self._release = release
        self._narration = narration
        self.turns = 0
        self.answer_started = asyncio.Event()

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
        self.turns += 1
        if self.turns == 1:
            if self._narration:
                yield StreamEvent(text=self._narration)
            yield _SEARCH
            return
        self.answer_started.set()
        yield StreamEvent(text=self._first)
        await self._release.wait()  # the provider's inter-token gap
        for chunk in self._rest:
            yield StreamEvent(text=chunk)
        yield StreamEvent(finish_reason="stop")


async def _run_gated(
    ctx: _Ctx, first: str, rest: list[str], *, narration: str = ""
) -> list[dict[str, object]]:
    release = asyncio.Event()
    backplane = InMemoryBackplane()
    stream_id = uuid.uuid4().hex
    passage = _passage(ctx.document_id, ctx.chunk_id, "taxes.pdf")

    async def _consume() -> list[dict[str, object]]:
        seen: list[dict[str, object]] = []
        async for env in backplane.subscribe(stream_id):
            seen.append(env)
            if env["type"] == "delta" and first.strip() in cast(
                str, cast("dict[str, object]", env["data"])["text"]
            ):
                release.set()
        return seen

    consumer = asyncio.create_task(_consume())
    await asyncio.sleep(0)
    gateway = _SearchThenGatedAnswer(first, rest, release, narration)
    runtime = _runtime(
        ctx,
        gateway=gateway,
        retrieval=_FakeRetrieval([passage]),
        backplane=backplane,
        text_coalesce_chars=10_000,  # the character budget never fires
        text_coalesce_seconds=0.04,
        clock=lambda: 100.0,  # constant: the add-time deadline never fires
        flush_sleep=_never_fires,  # the BE-4 timer never fires either
    )
    run_task = asyncio.create_task(
        runtime.run(
            stream_id=stream_id,
            session_id=ctx.session_id,
            question="What is the 2024 standard deduction?",
            model="anthropic/claude-opus-4.8",
            history=[],
            collection_ids=None,
        )
    )
    try:
        # Generous: turn 1 runs cold (imports, first projections) in this window.
        await asyncio.wait_for(gateway.answer_started.wait(), timeout=300.0)
        # The assertion window: once the synthesis turn has sent its first chunk,
        # it must reach the wire without any further provider event. Before #846
        # this never happened (deadlock), so a short bound cleanly separates the
        # two behaviours.
        await asyncio.wait_for(release.wait(), timeout=10.0)
        envs = await asyncio.wait_for(consumer, timeout=60.0)
        await asyncio.wait_for(run_task, timeout=60.0)
    finally:
        run_task.cancel()
    return envs


def _retracts(envs: list[dict[str, object]]) -> int:
    return sum(1 for e in envs if e["type"] == "event" and e.get("name") == "answer_retract")


async def test_synthesis_first_chunk_is_published_without_waiting_for_the_deadline(
    ctx: _Ctx,
) -> None:
    envs = await _run_gated(ctx, "The answer", [" is", " $14,600", "."])

    assert envs[-1]["type"] == "done"
    # The leading chunk went out alone, before the provider sent anything else;
    # the rest still coalesced into one pre-terminal flush.
    assert _texts_of(envs, "delta") == ["The answer", " is $14,600."]
    assert _retracts(envs) == 0
    assert _effective_answer(envs) == "The answer is $14,600." == await _stored_answer(ctx)
    seqs = [cast(int, e["seq"]) for e in envs]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)


async def test_narrated_tool_turn_is_still_debounced_and_never_retracted(ctx: _Ctx) -> None:
    """Short narration before the tool call is still silently reclassified. Only
    the synthesis turn leads, so the single-tool happy path has zero retractions,
    as the live #802 gate requires."""
    envs = await _run_gated(ctx, "It is", [" $14,600."], narration="Let me check.")

    assert envs[-1]["type"] == "done"
    assert _retracts(envs) == 0
    assert "Let me check." in "".join(_texts_of(envs, "narration"))
    assert _texts_of(envs, "delta") == ["It is", " $14,600."]
    assert _effective_answer(envs) == "It is $14,600." == await _stored_answer(ctx)


async def test_whitespace_only_chunks_do_not_trigger_the_leading_flush(ctx: _Ctx) -> None:
    # The leading envelope must carry visible text, so leading whitespace keeps
    # buffering and rides along with the first visible chunk.
    passage = _passage(ctx.document_id, ctx.chunk_id, "taxes.pdf")
    chunks = ["\n", " ", "Hello", " world"]
    envs = await _run_coalesced(
        ctx,
        gateway=_ScriptedGateway(
            [
                [_SEARCH],
                [*(StreamEvent(text=c) for c in chunks), StreamEvent(finish_reason="stop")],
            ]
        ),
        retrieval=_FakeRetrieval([passage]),
        text_coalesce_chars=10_000,
        text_coalesce_seconds=3_600.0,
    )
    assert _texts_of(envs, "delta") == ["\n Hello", " world"]


async def test_answer_without_a_tool_round_keeps_the_coalescing_policy(ctx: _Ctx) -> None:
    """Negative: a direct answer (no tool round yet) is unchanged. Under
    oversized budgets it is one envelope, delivered by the pre-terminal flush."""
    turn = [
        StreamEvent(text="Hello "),
        StreamEvent(text="world."),
        StreamEvent(finish_reason="stop"),
    ]
    envs = await _run_coalesced(
        ctx,
        gateway=_ScriptedGateway([turn]),
        retrieval=_FakeRetrieval([]),
        text_coalesce_chars=10_000,
        text_coalesce_seconds=3_600.0,
    )
    assert _texts_of(envs, "delta") == ["Hello world."]
