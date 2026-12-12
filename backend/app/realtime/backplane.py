"""Redis pub/sub backplane — the only Redis client owner (CC-6 #24).

Per the ADR-0004 boundary table, ``realtime/`` owns Redis. **Nobody else may
publish/subscribe Redis.** This module is the fan-out spine for streamed output:
the answer **producer** (the chat runtime, run as a background task off the send
handler) publishes the WS envelopes for a ``stream_id`` here, and the WS
**consumer** (the chat WS endpoint) subscribes to that ``stream_id`` and relays
them to the client. Producer and consumer are decoupled — they may even run in
different processes/instances — so the runtime is not bound to one socket.

Two implementations behind one :class:`Backplane` Protocol:

* :class:`RedisBackplane` — the production path over ``redis.asyncio`` pub/sub,
  with a bounded per-stream **replay** list so a subscriber that connects *after*
  the producer started still receives the envelopes it would otherwise miss (raw
  pub/sub has no buffering; the readiness :func:`ping` lives here too).
* :class:`InMemoryBackplane` — an in-process asyncio-queue fan-out used by the
  offline tests (and a single-process dev run), so the full streaming lifecycle
  is exercised without a running Redis.

Both implementations replay so a late subscriber is never silently empty: the
202 schedules the producer, which may publish ``start`` and even a near-instant
terminal *before* the WS client finishes connecting (authz → ``accept`` →
``subscribe``). A subscriber drains the replay before relaying live messages.

Envelopes are JSON dicts (the ``contracts/websocket-envelopes.schema.json``
shapes). A subscriber yields them until it sees a **terminal** envelope
(``done`` / ``error``) — the exactly-one-terminal lifecycle — or the stream is
explicitly closed.

**Connection ownership (issue #487).** :class:`RedisBackplane` keeps ONE pooled
client per event loop for the command path (``publish`` / ``bind_owner`` /
``get_owner``) and gives :meth:`RedisBackplane.subscribe` its own dedicated
pub/sub connection. The pooled client is released by
:meth:`RedisBackplane.aclose`, wired into the app lifespan via
:func:`app.api.deps.aclose_backplane`. Producer-side *batching* is not done here:
coalescing lives at the envelope-construction seam in the chat runtime, so the
replay list stores byte-identical envelopes to what the live channel delivers
(the #153 replay/live equivalence).
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections import defaultdict
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID

import anyio
import redis.asyncio as aioredis

from app.core.config import Settings
from app.core.logging import get_logger
from app.domain.client_tools import (
    ClientToolResultPayload,
    ClientToolState,
    PendingClientToolCall,
)

_log = get_logger(__name__)
# Reuse the existing app teardown grace, including for standalone callers.
_DEFAULT_CLEANUP_GRACE: float = Settings.model_fields["chat_shutdown_grace_seconds"].default

# Terminal envelope kinds: a subscriber stops after relaying one of these
# (exactly-one-terminal lifecycle, contracts/websocket-envelopes.schema.json).
_TERMINAL_TYPES = frozenset({"done", "error", "cancelled"})

# Post-terminal suggestions window (#489). A chat answer publishes its terminal
# ``done`` BEFORE generating follow-up suggestions (they were on the critical
# path). When ``done`` declares ``data.pendingSuggestions == True``, the terminal
# still settles the stream, but the subscriber holds open for a BOUNDED grace to
# relay one trailing ``event:suggestions`` — then stops at that event or at grace
# expiry, whichever comes first. Absent/false ⇒ today's behaviour exactly (stop at
# the terminal). This default is the offline/test fallback; the API constructs the
# production backplane with ``Settings.chat_suggestions_grace_seconds`` (suggestions
# timeout + margin), and it is always overridable per instance.
_DEFAULT_POST_TERMINAL_GRACE_SECONDS = 10.0

# Channel namespace so chat streams never collide with other realtime traffic.
_CHANNEL_PREFIX = "chat:stream:"
# Key namespace for the stream→owner binding (separate from the pub/sub channel).
_OWNER_PREFIX = "chat:stream-owner:"
# Key namespace for the cross-replica cancel signal (#574): the cancel endpoint
# SETs this key (same TTL as the owner binding) before publishing on that
# channel. The producer monitor interrupts in-flight I/O on any replica;
# the durable key closes subscribe/start races and supports boundary checks.
_CANCEL_PREFIX = "chat:stream-cancel:"
# Key namespaces for split-brain client tool execution (ADR-0045 §4.4, #1118).
_CLIENT_TOOL_PENDING_PREFIX = "chat:client-tool-pending:"
_CLIENT_TOOL_RESULT_PREFIX = "chat:client-tool-result:"
_CLIENT_TOOL_OUTPUT_BYTES_PREFIX = "chat:client-tool-output-bytes:"
_CLIENT_TOOL_SEQ_PREFIX = "chat:client-tool-seq:"
# Key/channel namespace for correlated interactive approval replies (ADR-0044, #501).
_REPLY_PREFIX = "chat:approval-decision:"
_APPROVAL_DECISION_PREFIX = _REPLY_PREFIX
# How long the owner binding lives. Comfortably outstrips the gap between the 202
# (when the binding is written) and the WS connect that follows it, while bounding
# how long a (single-use) stream id stays authoritative. Matches the access-token
# ceiling (spec 0004 §2.3) — a stream cannot outlive the token that minted it.
_OWNER_TTL_SECONDS = 900

# Key namespace for the per-stream replay list — separate from the pub/sub channel
# and the owner binding. The producer mirrors every envelope here so a subscriber
# that connects after publishing started can drain the head it missed.
_REPLAY_PREFIX = "chat:stream-replay:"
# Max envelopes retained per stream for replay — shared by both backplanes so a
# late subscriber sees the same bounded history regardless of implementation. A
# fresh stream uses a fresh id, so this only ever caps a single answer's output.
_MAX_REPLAY = 512
# The replay list must live at least as long as the owner binding that gates the
# connect: if a caller is still allowed to subscribe, the stream must still be
# replayable. Refreshed on every publish, so a long stream never expires mid-flight.
_REPLAY_TTL_SECONDS = _OWNER_TTL_SECONDS
# Redis sends a subscribe confirmation as the *first* message on a pub/sub
# connection. Draining it proves the subscription is registered server-side before
# we read the replay list (a separate connection), so an envelope published during
# the handshake cannot slip past both paths. Bounded so a silent Redis can't hang.
_SUBSCRIBE_CONFIRM_TYPES = frozenset({"subscribe", "psubscribe"})
_SUBSCRIBE_CONFIRM_TIMEOUT_SECONDS = 5.0

# How a Redis client is constructed (issue #487). ``redis.asyncio``'s client is
# not usefully typed for the paths used here (``from_url`` is untyped and the
# command returns are sync/async unions), so the client itself is held as ``Any``
# at this one boundary — the module's public surface stays fully typed. Injecting
# a factory is also what lets the lifecycle tests run without a live Redis.
RedisClientFactory = Callable[[], Any]


def _channel(stream_id: str) -> str:
    return f"{_CHANNEL_PREFIX}{stream_id}"


def _owner_key(stream_id: str) -> str:
    return f"{_OWNER_PREFIX}{stream_id}"


def _replay_key(stream_id: str) -> str:
    return f"{_REPLAY_PREFIX}{stream_id}"


def _cancel_key(stream_id: str) -> str:
    return f"{_CANCEL_PREFIX}{stream_id}"


def _client_tool_pending_key(stream_id: str, call_id: str) -> str:
    return f"{_CLIENT_TOOL_PENDING_PREFIX}{stream_id}:{call_id}"


def _client_tool_result_key(stream_id: str, call_id: str) -> str:
    return f"{_CLIENT_TOOL_RESULT_PREFIX}{stream_id}:{call_id}"


def _client_tool_output_bytes_key(stream_id: str, call_id: str) -> str:
    return f"{_CLIENT_TOOL_OUTPUT_BYTES_PREFIX}{stream_id}:{call_id}"


def _client_tool_seq_key(stream_id: str) -> str:
    return f"{_CLIENT_TOOL_SEQ_PREFIX}{stream_id}"


def _reply_key(correlation_id: str) -> str:
    return f"{_REPLY_PREFIX}{correlation_id}"


def _replay_safe(envelope: dict[str, Any]) -> dict[str, Any]:
    """Redis replay has no live principal. Withhold every dependent label and cell."""
    if envelope.get("type") != "event" or envelope.get("name") != "ui_block":
        return envelope
    from app.domain.ui_blocks import (
        KpiGridUiBlock,
        RedactedUiBlock,
        redact_ui_block,
        validate_ui_block,
    )

    data = dict(envelope["data"])
    message = UUID(str(data.pop("messageId")))
    block = validate_ui_block(data)
    if isinstance(block, RedactedUiBlock):
        return envelope
    refs = list(block.citation_refs)
    if isinstance(block, KpiGridUiBlock):
        for card in block.cards:
            refs.extend(card.citation_refs or ())
    if any(ref.kind == "dataset_cell" for ref in refs):
        return {
            **envelope,
            "data": redact_ui_block(block, reason="source_unavailable").to_ws_event_data(message),
        }
    return envelope


def _loads(raw: Any) -> dict[str, Any]:
    """Decode a Redis payload (``bytes`` or ``str``) into an envelope dict."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    envelope: dict[str, Any] = json.loads(raw)
    return _replay_safe(envelope)


def is_terminal(envelope: dict[str, Any]) -> bool:
    """True iff ``envelope`` is a terminal (``done``/``error``/``cancelled``) envelope."""
    return envelope.get("type") in _TERMINAL_TYPES


def _declares_pending_suggestions(envelope: dict[str, Any]) -> bool:
    """True iff ``envelope`` is a ``done`` that opts into a post-terminal window (#489)."""
    if envelope.get("type") != "done":
        return False
    data = envelope.get("data")
    return isinstance(data, dict) and data.get("pendingSuggestions") is True


def _is_suggestions(envelope: dict[str, Any]) -> bool:
    """True iff ``envelope`` is the post-terminal ``event:suggestions`` (#489)."""
    return envelope.get("type") == "event" and envelope.get("name") == "suggestions"


@dataclass(frozen=True, slots=True)
class StreamOwner:
    """The principal a stream is bound to — its asking owner + tenant.

    Written at the 202 (when the ``stream_id`` is minted) and read by the WS
    consumer before it subscribes, so an answer stream is only ever relayed to
    the user who asked the question (INV-1/INV-2, spec 0004 §2.1/§2.2).
    """

    owner_id: UUID
    tenant_id: UUID


@runtime_checkable
class Backplane(Protocol):
    """The pub/sub seam the chat runtime + WS endpoint share.

    The producer calls :meth:`publish` for each envelope of a ``stream_id``; the
    consumer iterates :meth:`subscribe` for that id and relays what it yields.
    Both sides depend on this Protocol, not a concrete client — so the in-memory
    fake and the real Redis backplane are interchangeable (testability + the
    ADR-0004 single-owner rule).
    """

    async def publish(self, stream_id: str, envelope: dict[str, Any]) -> None:
        """Publish one envelope to ``stream_id``'s channel."""
        ...

    def subscribe(self, stream_id: str) -> AsyncGenerator[dict[str, Any], None]:
        """Async-iterate envelopes for ``stream_id`` until a terminal one.

        Returned as an async generator so the consumer can ``aclose()`` it on
        disconnect (releasing the backplane connection deterministically).
        """
        ...

    async def bind_owner(self, stream_id: str, owner: StreamOwner) -> None:
        """Bind ``stream_id`` to the principal that may consume it (short TTL).

        Called at the 202 (mint time) so the WS consumer can later verify the
        connecting principal owns the stream before relaying a single envelope.
        """
        ...

    async def get_owner(self, stream_id: str) -> StreamOwner | None:
        """Return the principal ``stream_id`` is bound to, or ``None`` if unknown.

        ``None`` covers an unknown/expired id; the consumer must treat that
        identically to a mismatch (deny, existence non-disclosure).
        """
        ...

    async def signal_cancel(self, stream_id: str) -> None:
        """Record a user-cancellation request for ``stream_id`` (#574).

        The cross-replica half of Stop: the producer (wherever it runs)
        interrupts its active await via wait_cancel; boundary checks also read
        the durable key. Idempotent.
        """
        ...

    async def is_cancelled(self, stream_id: str) -> bool:
        """True iff cancellation was signalled for ``stream_id`` (#574)."""
        ...

    async def wait_cancel(self, stream_id: str, *, armed: asyncio.Event | None = None) -> None:
        """Wait for a durable cancel signal, including one sent before listening.

        ``armed`` (#859, optional) is set once this waiter is guaranteed to observe
        every later :meth:`signal_cancel` for ``stream_id``: the listener is in
        place and the durable check found no earlier signal. Callers may then
        rely on this waiter instead of polling :meth:`is_cancelled` while it
        runs. An implementation that cannot make that guarantee never sets it.
        """
        ...

    async def get_terminal(self, stream_id: str) -> dict[str, Any] | None:
        """Read the settled outcome from bounded replay on any replica."""
        ...

    async def publish_reply(
        self,
        correlation_id: str,
        payload: dict[str, Any],
        *,
        ttl_seconds: int = 360,
    ) -> None:
        """Atomically persist and publish a correlated reply (ADR-0044, #501)."""
        ...

    async def get_reply(self, correlation_id: str) -> dict[str, Any] | None:
        """Read a persisted correlated reply if already delivered, else ``None``."""
        ...

    async def await_reply(
        self,
        correlation_id: str,
        *,
        timeout_seconds: float,
        stream_id: str | None = None,
        armed: asyncio.Event | None = None,
    ) -> dict[str, Any] | None:
        """Wait for a correlated reply up to ``timeout_seconds`` (ADR-0044, #501).

        When ``stream_id`` is provided, also listens on ``_CANCEL_PREFIX`` and
        raises :class:`asyncio.CancelledError` immediately if the stream is
        cancelled before a reply arrives. Returns ``None`` on timeout.
        """
        ...


@runtime_checkable
class ClientToolBackplane(Backplane, Protocol):
    """Interactive backplane extension for remote-to-local client tools (ADR-0045 §4.4).

    Implemented by :class:`RedisBackplane` and :class:`InMemoryBackplane`.
    Headless/test sinks (``RunTranscriptSink``, ``DebugTraceSink``) deliberately
    do not implement this Protocol so non-interactive paths cannot dispatch
    client tools by construction.
    """

    async def register_client_tool_pending(self, pending: PendingClientToolCall) -> None:
        """Write authoritative server state before publishing ``event:client_tool_request``."""
        ...

    async def get_client_tool_pending(
        self, stream_id: str, call_id: str
    ) -> PendingClientToolCall | None:
        """Read pending client tool metadata, or ``None`` if unknown/expired."""
        ...

    async def update_client_tool_state(
        self, stream_id: str, call_id: str, state: ClientToolState
    ) -> None:
        """Transition a pending client tool call's state (e.g. cancelled/expired/settled)."""
        ...

    async def settle_client_tool_result(
        self, stream_id: str, call_id: str, result: ClientToolResultPayload
    ) -> Literal["recorded", "conflict"]:
        """Atomically settle ``call_id`` once (single-use correlation) and wake waiters."""
        ...

    async def get_client_tool_result(
        self, stream_id: str, call_id: str
    ) -> ClientToolResultPayload | None:
        """Read the settled client tool result, if already recorded."""
        ...

    async def wait_client_tool_result(
        self, stream_id: str, call_id: str, *, armed: asyncio.Event | None = None
    ) -> ClientToolResultPayload:
        """Block until ``call_id`` settles on any replica (subscribe-before-check)."""
        ...

    async def reserve_client_tool_output_bytes(
        self, stream_id: str, call_id: str, chunk_bytes: int, *, max_total_bytes: int
    ) -> bool:
        """Reserve ``chunk_bytes`` against ``max_total_bytes`` for ``call_id``."""
        ...

    async def next_stream_seq(self, stream_id: str) -> int:
        """Allocate a monotonic ``seq`` for out-of-band stream events (e.g. ``code_output``)."""
        ...

    async def get_last_seq(self, stream_id: str) -> int:
        """Return the highest ``seq`` published on ``stream_id`` (``-1`` if empty)."""
        ...


class RedisBackplane:
    """Redis-backed pub/sub fan-out (the production backplane).

    **One pooled client per event loop** (issue #487). ``publish`` /
    ``bind_owner`` / ``get_owner`` share a single lazily-created
    ``redis.asyncio`` client instead of opening and tearing one down per call —
    a streamed answer used to pay a TCP connect (plus any auth/TLS handshake)
    and a close for *every* envelope, serialised into streaming throughput.
    ``subscribe`` still takes its own dedicated connection: a pub/sub connection
    cannot be shared with ordinary commands, and its lifetime is the
    subscription's, not the process's.

    The lazy client is keyed by the **running event loop**, so a client whose
    connections were opened on a now-closed loop is never reused — the #140
    engine-per-loop failure mode. That is what keeps the class Celery-safe: a
    warm prefork worker runs each task on a fresh loop (``tasks/runner.run_task``)
    and simply gets its own client for that run, exactly as ``search/store.py``
    builds a per-run store. The API process has one serving loop, so it creates
    one client, released by :meth:`aclose` from the app lifespan.

    ``client_factory`` is the injectable construction seam: production leaves it
    ``None`` (``redis.asyncio.from_url``); lifecycle/failure tests inject a fake
    so they need no live Redis.
    """

    def __init__(
        self,
        redis_url: str,
        *,
        client_factory: RedisClientFactory | None = None,
        post_terminal_grace_seconds: float = _DEFAULT_POST_TERMINAL_GRACE_SECONDS,
        cleanup_grace_seconds: float = _DEFAULT_CLEANUP_GRACE,
        stream_ttl_seconds: int = _OWNER_TTL_SECONDS,
    ) -> None:
        self._redis_url = redis_url
        self._stream_ttl_seconds = max(_OWNER_TTL_SECONDS, stream_ttl_seconds)
        self._client_factory: RedisClientFactory = client_factory or self._connect
        # The pooled client and the loop it was built on (``None`` until first
        # use — construction stays I/O-free and loop-free, so the process-wide
        # singleton in ``api/deps.py`` can be built at import time).
        self._pool: Any | None = None
        self._pool_loop: asyncio.AbstractEventLoop | None = None
        # How long ``subscribe`` holds open after a ``done`` that declared
        # ``pendingSuggestions`` (#489), waiting for one trailing suggestions event.
        self._post_terminal_grace_seconds = post_terminal_grace_seconds
        if cleanup_grace_seconds <= 0:
            raise ValueError("cleanup_grace_seconds must be positive")
        self._cleanup_grace_seconds = cleanup_grace_seconds

    def _connect(self) -> Any:
        """Open a new client for this backplane's URL (the default factory)."""
        return aioredis.from_url(self._redis_url)  # type: ignore[no-untyped-call]

    def _client(self) -> Any:
        """The pooled client for the RUNNING loop, created on first use.

        Keyed on the running loop so a client built on another (by then dead)
        loop is never handed out — reusing one is the "attached to a different
        loop" failure the #140 engine-per-loop fix exists to prevent. A stale
        client is dropped rather than closed: its sockets died with its loop, and
        awaiting its close from *this* loop would touch a foreign one.
        """
        loop = asyncio.get_running_loop()
        if self._pool is None or self._pool_loop is not loop:
            self._pool = self._client_factory()
            self._pool_loop = loop
        return self._pool

    async def aclose(self) -> None:
        """Release the pooled client (app lifespan shutdown; idempotent).

        A no-op when nothing was ever published (the offline tests, or a process
        that only ever subscribed), so create *and* close stay on one event loop
        — the same hygiene :func:`app.search.aclose_search_store` follows. The
        backplane stays usable afterwards: the next call re-creates the client.
        """
        client, loop = self._pool, self._pool_loop
        self._pool = None
        self._pool_loop = None
        if client is None:
            return
        if loop is not None and loop is not asyncio.get_running_loop():
            # Built on another loop (a finished Celery task's): its connections
            # went with it and closing from here would touch a foreign loop.
            return
        await client.aclose()

    async def publish(self, stream_id: str, envelope: dict[str, Any]) -> None:
        """Publish one envelope — live fan-out **and** bounded replay.

        The envelope is ``PUBLISH``ed for any already-connected subscriber *and*
        appended to a capped, TTL'd replay list. Raw Redis pub/sub has no
        buffering, so a subscriber that connects after the producer started — the
        realistic ``202`` → WS-connect flow, and guaranteed for a fast/instant
        stream — would otherwise miss every envelope. The replay list is the Redis
        analogue of :class:`InMemoryBackplane`'s buffer; a new subscriber drains it
        before going live, closing the late-subscriber race (#153).

        ``RPUSH`` is ordered before ``PUBLISH`` on one pipeline, so the envelope is
        durable in the list no later than it is delivered live. Combined with the
        consumer's subscribe-then-replay order, every envelope arrives via the
        replay, the live channel, or both — never neither.

        Runs on the **pooled** client (#487): the commands are the same, only the
        connection is now reused across the answer instead of rebuilt per envelope.
        """
        client = self._client()
        payload = json.dumps(_replay_safe(envelope))
        replay_key = _replay_key(stream_id)
        async with client.pipeline(transaction=False) as pipe:
            pipe.rpush(replay_key, payload)
            pipe.ltrim(replay_key, -_MAX_REPLAY, -1)
            pipe.expire(replay_key, self._stream_ttl_seconds)
            pipe.publish(_channel(stream_id), payload)
            await pipe.execute()

    async def bind_owner(self, stream_id: str, owner: StreamOwner) -> None:
        """Persist ``stream_id``'s owner binding with a short TTL (``SETEX``).

        On the pooled client (#487 / #492 AC-3) — this runs inside the ``202``
        request, so a per-call connect/teardown sat directly on the send path.
        """
        payload = json.dumps({"owner_id": str(owner.owner_id), "tenant_id": str(owner.tenant_id)})
        await self._client().set(_owner_key(stream_id), payload, ex=self._stream_ttl_seconds)

    async def get_owner(self, stream_id: str) -> StreamOwner | None:
        """Read ``stream_id``'s owner binding, or ``None`` if absent/expired."""
        raw = await self._client().get(_owner_key(stream_id))
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        data = json.loads(raw)
        return StreamOwner(owner_id=UUID(data["owner_id"]), tenant_id=UUID(data["tenant_id"]))

    async def signal_cancel(self, stream_id: str) -> None:
        """Atomically persist and notify so caller death cannot split the signal."""
        async with self._client().pipeline(transaction=True) as pipe:
            pipe.set(_cancel_key(stream_id), "1", ex=self._stream_ttl_seconds)
            pipe.publish(_cancel_key(stream_id), "1")
            await pipe.execute()

    async def is_cancelled(self, stream_id: str) -> bool:
        """True iff the cancel key exists for ``stream_id``."""
        return bool(await self._client().exists(_cancel_key(stream_id)))

    async def wait_cancel(self, stream_id: str, *, armed: asyncio.Event | None = None) -> None:
        client = self._client_factory()
        pubsub = client.pubsub()
        channel = _cancel_key(stream_id)
        try:
            await pubsub.subscribe(channel)
            await self._await_subscribe_confirmed(pubsub)
            if await self.is_cancelled(stream_id):
                return
            # Subscribed (confirmed) before the durable check came back clear:
            # every later signal_cancel PUBLISH now reaches this listener.
            if armed is not None:
                armed.set()
            async for message in pubsub.listen():
                if message.get("type") == "message":
                    return
        finally:
            await self._close_subscriber(client, pubsub, channel, active_error=sys.exception())

    async def get_terminal(self, stream_id: str) -> dict[str, Any] | None:
        for raw in reversed(await self._client().lrange(_replay_key(stream_id), 0, -1)):
            envelope = _loads(raw)
            if is_terminal(envelope):
                return envelope
        return None

    async def register_client_tool_pending(self, pending: PendingClientToolCall) -> None:
        payload = json.dumps(pending.to_dict())
        await self._client().set(
            _client_tool_pending_key(pending.stream_id, pending.call_id),
            payload,
            ex=self._stream_ttl_seconds,
        )

    async def get_client_tool_pending(
        self, stream_id: str, call_id: str
    ) -> PendingClientToolCall | None:
        raw = await self._client().get(_client_tool_pending_key(stream_id, call_id))
        if raw is None:
            return None
        return PendingClientToolCall.from_dict(_loads(raw))

    async def update_client_tool_state(
        self, stream_id: str, call_id: str, state: ClientToolState
    ) -> None:
        pending = await self.get_client_tool_pending(stream_id, call_id)
        if pending is None:
            return
        updated = replace(pending, state=state)
        await self.register_client_tool_pending(updated)

    async def settle_client_tool_result(
        self, stream_id: str, call_id: str, result: ClientToolResultPayload
    ) -> Literal["recorded", "conflict"]:
        pending = await self.get_client_tool_pending(stream_id, call_id)
        if pending is None or pending.state in ("settled", "cancelled", "expired"):
            return "conflict"
        result_key = _client_tool_result_key(stream_id, call_id)
        payload = json.dumps(result.to_dict())
        # Single-use atomic settlement (SET NX EX): duplicate submissions conflict (409).
        stored = await self._client().set(
            result_key,
            payload,
            nx=True,
            ex=self._stream_ttl_seconds,
        )
        if not stored:
            return "conflict"
        updated_pending = json.dumps(replace(pending, state="settled").to_dict())
        async with self._client().pipeline(transaction=True) as pipe:
            pipe.set(
                _client_tool_pending_key(stream_id, call_id),
                updated_pending,
                ex=self._stream_ttl_seconds,
            )
            pipe.publish(result_key, "1")
            await pipe.execute()
        return "recorded"

    async def get_client_tool_result(
        self, stream_id: str, call_id: str
    ) -> ClientToolResultPayload | None:
        raw = await self._client().get(_client_tool_result_key(stream_id, call_id))
        if raw is None:
            return None
        return ClientToolResultPayload.from_dict(_loads(raw))

    async def wait_client_tool_result(
        self, stream_id: str, call_id: str, *, armed: asyncio.Event | None = None
    ) -> ClientToolResultPayload:
        client = self._client_factory()
        pubsub = client.pubsub()
        channel = _client_tool_result_key(stream_id, call_id)
        try:
            await pubsub.subscribe(channel)
            await self._await_subscribe_confirmed(pubsub)
            existing = await self.get_client_tool_result(stream_id, call_id)
            if existing is not None:
                return existing
            if armed is not None:
                armed.set()
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue
                settled = await self.get_client_tool_result(stream_id, call_id)
                if settled is not None:
                    return settled
            raise RuntimeError("Client tool result subscription closed before settlement.")
        finally:
            await self._close_subscriber(client, pubsub, channel, active_error=sys.exception())

    async def reserve_client_tool_output_bytes(
        self, stream_id: str, call_id: str, chunk_bytes: int, *, max_total_bytes: int
    ) -> bool:
        key = _client_tool_output_bytes_key(stream_id, call_id)
        client = self._client()
        new_total = int(await client.incrby(key, chunk_bytes))
        await client.expire(key, self._stream_ttl_seconds)
        if new_total > max_total_bytes:
            await client.decrby(key, chunk_bytes)
            return False
        return True

    async def get_last_seq(self, stream_id: str) -> int:
        client = self._client()
        last_seq = -1
        raw_tail = await client.lindex(_replay_key(stream_id), -1)
        if raw_tail is not None:
            envelope = _loads(raw_tail)
            seq = envelope.get("seq")
            if isinstance(seq, int):
                last_seq = max(last_seq, seq)
        raw_counter = await client.get(_client_tool_seq_key(stream_id))
        if raw_counter is not None:
            try:
                last_seq = max(last_seq, int(raw_counter))
            except (TypeError, ValueError):
                pass
        return last_seq

    async def next_stream_seq(self, stream_id: str) -> int:
        client = self._client()
        key = _client_tool_seq_key(stream_id)
        replay_last = await self.get_last_seq(stream_id)
        candidate = int(await client.incr(key))
        if candidate <= replay_last:
            candidate = replay_last + 1
            await client.set(key, str(candidate), ex=self._stream_ttl_seconds)
        else:
            await client.expire(key, self._stream_ttl_seconds)
        return candidate

    async def publish_reply(
        self,
        correlation_id: str,
        payload: dict[str, Any],
        *,
        ttl_seconds: int = 360,
    ) -> None:
        """Atomically SETEX + PUBLISH a correlated reply on ``chat:approval-decision:*``."""
        key = _reply_key(correlation_id)
        raw = json.dumps(payload)
        ex = max(int(ttl_seconds), 120)
        async with self._client().pipeline(transaction=True) as pipe:
            pipe.set(key, raw, ex=ex)
            pipe.publish(key, raw)
            await pipe.execute()

    async def get_reply(self, correlation_id: str) -> dict[str, Any] | None:
        """Read a durable correlated reply if present, else ``None``."""
        raw = await self._client().get(_reply_key(correlation_id))
        if raw is None:
            return None
        return _loads(raw)

    async def await_reply(
        self,
        correlation_id: str,
        *,
        timeout_seconds: float,
        stream_id: str | None = None,
        armed: asyncio.Event | None = None,
    ) -> dict[str, Any] | None:
        """Race-free correlated reply waiter respecting ``_CANCEL_PREFIX`` cancellation."""
        client = self._client_factory()
        pubsub = client.pubsub()
        reply_channel = _reply_key(correlation_id)
        cancel_channel = _cancel_key(stream_id) if stream_id is not None else None
        channels = (
            (reply_channel, cancel_channel) if cancel_channel is not None else (reply_channel,)
        )
        try:
            await pubsub.subscribe(*channels)
            for _ in channels:
                await self._await_subscribe_confirmed(pubsub)
            if stream_id is not None and await self.is_cancelled(stream_id):
                raise asyncio.CancelledError
            existing = await self.get_reply(correlation_id)
            if existing is not None:
                return existing
            if armed is not None:
                armed.set()
            if timeout_seconds <= 0:
                return None
            deadline = asyncio.get_running_loop().time() + timeout_seconds
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return None
                message = await pubsub.get_message(timeout=remaining)
                if message is None:
                    return None
                if message.get("type") != "message":
                    continue
                msg_channel = message.get("channel")
                if isinstance(msg_channel, bytes):
                    msg_channel = msg_channel.decode("utf-8")
                if cancel_channel is not None and msg_channel == cancel_channel:
                    raise asyncio.CancelledError
                if msg_channel == reply_channel:
                    raw = message.get("data")
                    if raw is not None:
                        return _loads(raw)
        finally:
            await self._close_subscriber(client, pubsub, channels, active_error=sys.exception())

    # ADR-0044 §4.3 approval-named aliases
    publish_approval_decision = publish_reply
    get_approval_decision = get_reply
    wait_approval_decision = await_reply

    async def subscribe(self, stream_id: str) -> AsyncGenerator[dict[str, Any], None]:
        """Subscribe to ``stream_id`` and yield envelopes until a terminal one.

        Order matters for the late-subscriber fix: (1) ``SUBSCRIBE`` to the live
        channel and wait for Redis to confirm it, (2) replay the buffered list,
        then (3) relay live messages — skipping any whose ``seq`` the replay
        already delivered (an envelope published during the handshake can land in
        both). Stops after relaying one ``done``/``error`` envelope, *including* a
        terminal already sitting in the replay (the producer finished before we
        connected — the exact case raw pub/sub dropped). The pub/sub connection is
        always closed in the ``finally`` (disconnect / cancellation / terminal), so
        no Redis connection leaks.

        **Post-terminal suggestions window (#489).** When the terminal is a ``done``
        that declares ``data.pendingSuggestions``, the subscription does NOT stop at
        it: it keeps relaying for a bounded grace and stops at the first
        ``event:suggestions`` OR at grace expiry. This holds whether the terminal was
        found in the replay (the realistic 202→connect client whose replay already
        buffered ``done``, so the replay loop must fall THROUGH rather than return) or
        on the live channel (the concurrent subscriber). The trailing suggestions
        event carries a ``seq`` strictly above the terminal's — it is the same
        producer's monotonic counter — so the replay/live dedup below is unaffected.

        Deliberately **not** on the pooled publisher client (#487): a pub/sub
        connection cannot carry ordinary commands, and this one's lifetime is the
        subscription's — closing it here must never take the process-wide
        publisher down with it. One connection serves the whole subscription, so
        the consumer side was already O(1) and is unchanged.
        """
        client = self._client_factory()
        pubsub = client.pubsub()
        channel = _channel(stream_id)
        try:
            await pubsub.subscribe(channel)
            # Confirm the subscription is registered server-side before reading the
            # replay list (a separate connection): otherwise an envelope published
            # in the gap could be absent from the list *and* missed live.
            await self._await_subscribe_confirmed(pubsub)

            # Replay the head the producer published before we connected (incl. a
            # terminal if it already finished). Track the high-water seq so the
            # live loop relays each envelope exactly once. ``awaiting_suggestions``
            # flips once a pending-suggestions terminal is relayed (#489).
            replayed_seq = -1
            awaiting_suggestions = False
            for raw in await client.lrange(_replay_key(stream_id), 0, -1):
                envelope = _loads(raw)
                seq = envelope.get("seq")
                if isinstance(seq, int):
                    replayed_seq = max(replayed_seq, seq)
                yield envelope
                if awaiting_suggestions:
                    # The pending terminal was already replayed; the suggestions
                    # event may be the very next buffered entry.
                    if _is_suggestions(envelope):
                        return
                elif is_terminal(envelope):
                    if not _declares_pending_suggestions(envelope):
                        return
                    awaiting_suggestions = True

            # Live relay — only while no terminal has been seen yet. Once a
            # pending-suggestions terminal is relayed (here or from the replay
            # above), the UNBOUNDED ``listen()`` is skipped for the bounded
            # ``_grace_relay`` so a producer that never publishes the trailing
            # event cannot hang the consumer (#489).
            if not awaiting_suggestions:
                async for message in pubsub.listen():
                    if message.get("type") != "message":
                        continue
                    raw = message.get("data")
                    if raw is None:
                        continue
                    envelope = _loads(raw)
                    seq = envelope.get("seq")
                    # Drop anything the replay already delivered (seq is monotonic
                    # per stream), so an envelope in both the list and the live
                    # channel is relayed once.
                    if isinstance(seq, int) and seq <= replayed_seq:
                        continue
                    yield envelope
                    if is_terminal(envelope):
                        if not _declares_pending_suggestions(envelope):
                            return
                        awaiting_suggestions = True
                        break

            if awaiting_suggestions:
                async for envelope in self._grace_relay(pubsub, replayed_seq):
                    yield envelope
                    if _is_suggestions(envelope):
                        return
        finally:
            await self._close_subscriber(client, pubsub, channel, active_error=sys.exception())

    async def _close_subscriber(
        self,
        client: Any,
        pubsub: Any,
        channel: str | tuple[str, ...],
        *,
        active_error: BaseException | None,
    ) -> None:
        """Close only this subscriber's handles under the existing shutdown grace.

        AnyIO cancels at every checkpoint, including during generator close after
        the WS terminal. Shield each operation independently so an unsubscribe
        failure/timeout cannot skip either close; the three shares sum to the
        configured app shutdown grace. Keep an original error/cancellation intact.
        """
        channels = (channel,) if isinstance(channel, str) else channel
        failures: list[BaseException] = []
        for operation, hook, args in (
            ("unsubscribe", pubsub.unsubscribe, channels),
            ("pubsub_close", pubsub.aclose, ()),
            ("client_close", client.aclose, ()),
        ):
            try:
                with anyio.fail_after(self._cleanup_grace_seconds / 3, shield=True):
                    await hook(*args)
            except BaseException as exc:
                failures.append(exc)
                _log.warning(
                    "realtime.subscriber_cleanup_failed",
                    operation=operation,
                    error_type=type(exc).__name__,
                )
        if failures:
            original = active_error if active_error is not None else failures[0]
            for failure in failures:
                if failure is not original:
                    original.add_note(f"Redis subscriber cleanup failed: {type(failure).__name__}")
            if active_error is None:
                raise original

    async def _grace_relay(
        self, pubsub: Any, replayed_seq: int
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Relay live envelopes for the bounded post-terminal grace, then stop (#489).

        Entered only after a ``done`` that declared ``pendingSuggestions``. Uses a
        single wall-clock deadline (``get_message`` with the remaining budget) so a
        producer that never publishes the trailing event cannot hold the consumer
        open past the grace. The caller stops at the first ``event:suggestions``.
        """
        deadline = asyncio.get_running_loop().time() + self._post_terminal_grace_seconds
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return
            message = await pubsub.get_message(timeout=remaining)
            if message is None:
                return
            if message.get("type") != "message":
                continue
            raw = message.get("data")
            if raw is None:
                continue
            envelope = _loads(raw)
            seq = envelope.get("seq")
            if isinstance(seq, int) and seq <= replayed_seq:
                continue
            yield envelope

    @staticmethod
    async def _await_subscribe_confirmed(pubsub: Any) -> None:
        """Block until Redis acknowledges the ``SUBSCRIBE`` (or a bounded timeout).

        The acknowledgement is the first message on a fresh pub/sub connection, so
        a single drained message proves the subscription is live. On timeout we
        proceed best-effort rather than hang a silent connection forever.
        """
        while True:
            message = await pubsub.get_message(timeout=_SUBSCRIBE_CONFIRM_TIMEOUT_SECONDS)
            if message is None:
                return
            if message.get("type") in _SUBSCRIBE_CONFIRM_TYPES:
                return


class InMemoryBackplane:
    """In-process asyncio-queue fan-out (offline tests / single-process dev).

    A per-``stream_id`` set of subscriber queues; :meth:`publish` puts the
    envelope on each live queue. The same exactly-one-terminal contract holds: a
    subscriber yields until it sees a terminal envelope, then drops its queue.

    **Short replay buffer.** Like :class:`RedisBackplane` (which mirrors envelopes
    into a capped Redis list), this keeps a bounded in-process replay of each
    stream's envelopes (including a completed one's terminal) so a subscriber that
    joins *after* the producer started — even after it finished — still receives
    the full stream. That is the realistic flow (a client connects to the WS right
    after the 202) and removes test-ordering flakiness; the buffer is capped
    (``_MAX_REPLAY``, shared with the Redis path) per stream and a fresh stream
    uses a fresh id. Production uses :class:`RedisBackplane`.

    This is **not** cross-process — it exists so the streaming lifecycle is
    testable without Redis.
    """

    def __init__(
        self, *, post_terminal_grace_seconds: float = _DEFAULT_POST_TERMINAL_GRACE_SECONDS
    ) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)
        self._replay: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._owners: dict[str, StreamOwner] = {}
        self._cancelled: set[str] = set()
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._client_tool_pending: dict[tuple[str, str], PendingClientToolCall] = {}
        self._client_tool_results: dict[tuple[str, str], ClientToolResultPayload] = {}
        self._client_tool_result_events: dict[tuple[str, str], asyncio.Event] = {}
        self._client_tool_output_bytes: dict[tuple[str, str], int] = {}
        self._stream_seq_floor: dict[str, int] = {}
        self._replies: dict[str, dict[str, Any]] = {}
        self._reply_events: dict[str, asyncio.Event] = {}
        # Mirrors the Redis path (#489): how long ``subscribe`` holds open after a
        # ``done(pendingSuggestions=true)`` for the one trailing suggestions event.
        self._post_terminal_grace_seconds = post_terminal_grace_seconds

    async def publish(self, stream_id: str, envelope: dict[str, Any]) -> None:
        envelope = _replay_safe(envelope)
        buf = self._replay[stream_id]
        buf.append(envelope)
        if len(buf) > _MAX_REPLAY:
            del buf[0 : len(buf) - _MAX_REPLAY]
        for queue in list(self._subscribers.get(stream_id, ())):
            queue.put_nowait(envelope)

    async def bind_owner(self, stream_id: str, owner: StreamOwner) -> None:
        self._owners[stream_id] = owner

    async def get_owner(self, stream_id: str) -> StreamOwner | None:
        return self._owners.get(stream_id)

    async def signal_cancel(self, stream_id: str) -> None:
        self._cancelled.add(stream_id)
        self._cancel_events.setdefault(stream_id, asyncio.Event()).set()

    async def is_cancelled(self, stream_id: str) -> bool:
        return stream_id in self._cancelled

    async def wait_cancel(self, stream_id: str, *, armed: asyncio.Event | None = None) -> None:
        if stream_id not in self._cancelled:
            event = self._cancel_events.setdefault(stream_id, asyncio.Event())
            if armed is not None:
                armed.set()
            await event.wait()

    async def get_terminal(self, stream_id: str) -> dict[str, Any] | None:
        return next(
            (env for env in reversed(self._replay.get(stream_id, ())) if is_terminal(env)),
            None,
        )

    async def register_client_tool_pending(self, pending: PendingClientToolCall) -> None:
        self._client_tool_pending[(pending.stream_id, pending.call_id)] = pending

    async def get_client_tool_pending(
        self, stream_id: str, call_id: str
    ) -> PendingClientToolCall | None:
        return self._client_tool_pending.get((stream_id, call_id))

    async def update_client_tool_state(
        self, stream_id: str, call_id: str, state: ClientToolState
    ) -> None:
        key = (stream_id, call_id)
        pending = self._client_tool_pending.get(key)
        if pending is None:
            return
        self._client_tool_pending[key] = replace(pending, state=state)

    async def settle_client_tool_result(
        self, stream_id: str, call_id: str, result: ClientToolResultPayload
    ) -> Literal["recorded", "conflict"]:
        key = (stream_id, call_id)
        pending = self._client_tool_pending.get(key)
        if pending is None or pending.state in ("settled", "cancelled", "expired"):
            return "conflict"
        if key in self._client_tool_results:
            return "conflict"
        self._client_tool_results[key] = result
        self._client_tool_pending[key] = replace(pending, state="settled")
        self._client_tool_result_events.setdefault(key, asyncio.Event()).set()
        return "recorded"

    async def get_client_tool_result(
        self, stream_id: str, call_id: str
    ) -> ClientToolResultPayload | None:
        return self._client_tool_results.get((stream_id, call_id))

    async def wait_client_tool_result(
        self, stream_id: str, call_id: str, *, armed: asyncio.Event | None = None
    ) -> ClientToolResultPayload:
        key = (stream_id, call_id)
        existing = self._client_tool_results.get(key)
        if existing is not None:
            return existing
        event = self._client_tool_result_events.setdefault(key, asyncio.Event())
        if armed is not None:
            armed.set()
        await event.wait()
        return self._client_tool_results[key]

    async def reserve_client_tool_output_bytes(
        self, stream_id: str, call_id: str, chunk_bytes: int, *, max_total_bytes: int
    ) -> bool:
        key = (stream_id, call_id)
        current = self._client_tool_output_bytes.get(key, 0)
        if current + chunk_bytes > max_total_bytes:
            return False
        self._client_tool_output_bytes[key] = current + chunk_bytes
        return True

    async def get_last_seq(self, stream_id: str) -> int:
        last_seq = self._stream_seq_floor.get(stream_id, -1)
        for envelope in self._replay.get(stream_id, ()):
            seq = envelope.get("seq")
            if isinstance(seq, int):
                last_seq = max(last_seq, seq)
        return last_seq

    async def next_stream_seq(self, stream_id: str) -> int:
        next_val = (await self.get_last_seq(stream_id)) + 1
        self._stream_seq_floor[stream_id] = next_val
        return next_val

    async def publish_reply(
        self,
        correlation_id: str,
        payload: dict[str, Any],
        *,
        ttl_seconds: int = 360,
    ) -> None:
        del ttl_seconds
        self._replies[correlation_id] = dict(payload)
        self._reply_events.setdefault(correlation_id, asyncio.Event()).set()

    async def get_reply(self, correlation_id: str) -> dict[str, Any] | None:
        payload = self._replies.get(correlation_id)
        return dict(payload) if payload is not None else None

    async def await_reply(
        self,
        correlation_id: str,
        *,
        timeout_seconds: float,
        stream_id: str | None = None,
        armed: asyncio.Event | None = None,
    ) -> dict[str, Any] | None:
        if stream_id is not None and stream_id in self._cancelled:
            raise asyncio.CancelledError
        existing = self._replies.get(correlation_id)
        if existing is not None:
            return dict(existing)
        reply_event = self._reply_events.setdefault(correlation_id, asyncio.Event())
        cancel_event = (
            self._cancel_events.setdefault(stream_id, asyncio.Event())
            if stream_id is not None
            else None
        )
        if armed is not None:
            armed.set()
        if timeout_seconds <= 0:
            return None
        if cancel_event is None:
            try:
                await asyncio.wait_for(reply_event.wait(), timeout=timeout_seconds)
            except TimeoutError:
                return None
            payload = self._replies.get(correlation_id)
            return dict(payload) if payload is not None else None

        reply_task = asyncio.create_task(reply_event.wait())
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, pending = await asyncio.wait(
                {reply_task, cancel_task},
                timeout=timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if cancel_task in done and not cancel_task.cancelled():
                raise asyncio.CancelledError
            if reply_task in done and not reply_task.cancelled():
                payload = self._replies.get(correlation_id)
                return dict(payload) if payload is not None else None
            return None
        except BaseException:
            for task in (reply_task, cancel_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(reply_task, cancel_task, return_exceptions=True)
            raise

    # ADR-0044 §4.3 approval-named aliases
    publish_approval_decision = publish_reply
    get_approval_decision = get_reply
    wait_approval_decision = await_reply

    async def subscribe(self, stream_id: str) -> AsyncGenerator[dict[str, Any], None]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        # Replay anything already published for this stream so a late subscriber
        # does not miss the opening envelopes, then receive live ones.
        for envelope in list(self._replay.get(stream_id, ())):
            queue.put_nowait(envelope)
        self._subscribers[stream_id].add(queue)
        try:
            while True:
                envelope = await queue.get()
                yield envelope
                if not is_terminal(envelope):
                    continue
                # A non-pending terminal stops here (today's behaviour). A
                # ``done(pendingSuggestions=true)`` holds open for the bounded
                # grace and stops at the first ``event:suggestions`` OR at grace
                # expiry — the same post-terminal window the Redis path relays (#489).
                if not _declares_pending_suggestions(envelope):
                    return
                deadline = asyncio.get_running_loop().time() + self._post_terminal_grace_seconds
                while True:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        return
                    try:
                        envelope = await asyncio.wait_for(queue.get(), timeout=remaining)
                    except TimeoutError:
                        return
                    yield envelope
                    if _is_suggestions(envelope):
                        return
                # unreachable: both inner branches return
        finally:
            subs = self._subscribers.get(stream_id)
            if subs is not None:
                subs.discard(queue)
                if not subs:
                    self._subscribers.pop(stream_id, None)


async def ping(redis_url: str) -> None:
    """Open a transient async client and ``PING`` Redis, then close it."""
    client = aioredis.from_url(redis_url)  # type: ignore[no-untyped-call]  # redis from_url is untyped
    try:
        await client.ping()
    finally:
        await client.aclose()
