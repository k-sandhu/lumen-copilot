"""Shared, loop-scoped HTTP connection pool for LiteLLM's OpenAI SDK clients (#854).

Why this exists
---------------
Pinned LiteLLM (1.55.9) builds an ``openai.AsyncOpenAI`` per credential set and
caches it process-wide; for the OpenRouter route it ignores a per-call
``client=``. The only supported injection point is ``litellm.aclient_session``,
the ``httpx.AsyncClient`` every such SDK client is built on. This module owns
that session.

It fixes two things:

1. **Keep-alive across streamed turns.** The pinned OpenAI SDK stops reading a
   streamed completion at the SSE ``data: [DONE]`` event and closes the
   response while the HTTP/1.1 chunked terminator is still unread. httpcore then
   discards the connection instead of pooling it, so every model turn paid a
   fresh TCP+TLS handshake (~65-75 ms measured on #802). A response whose bytes
   already ended with ``data: [DONE]`` is drained for a tiny, bounded budget
   (``_DRAIN_MAX_BYTES`` / ``_DRAIN_TIMEOUT_SECONDS``) on close so the
   connection returns to the pool. A response closed *before* the SSE terminal
   (consumer Stop, provider error, timeout) is never drained: it closes exactly
   as before, so cancellation stays prompt (spec 0028).
2. **Event-loop ownership.** Connections are pooled per running event loop
   (a ``WeakKeyDictionary`` of transports), never shared across loops, and the
   owning loop retires its pool via :func:`aclose_provider_session` (app
   shutdown and ``run_task``'s ``finally``) - the #140/#780 rule.

Credentials are never held here. The session carries no default headers or
auth: each SDK client sends its own ``Authorization`` (per tenant/provider
route) on every request; only TCP/TLS connections to the same origin are
pooled. A session configured by someone else (``litellm.aclient_session`` was
already set) is borrowed and left untouched.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from threading import RLock
from typing import Any
from weakref import WeakKeyDictionary

import httpx

# The SSE terminal the OpenAI SDK stops at. Only a response whose received bytes
# already end with it is drained on close.
_SSE_DONE = b"data: [DONE]"
_TAIL_KEEP = 64
_DRAIN_MAX_BYTES = 64 * 1024
_DRAIN_TIMEOUT_SECONDS = 0.05


class _TailDrainingStream(httpx.AsyncByteStream):
    """Wrap a response body; on close, finish a stream that already sent ``[DONE]``."""

    def __init__(self, inner: httpx.AsyncByteStream) -> None:
        self._inner = inner
        self._iterator: AsyncIterator[bytes] | None = None
        self._tail = b""
        self._exhausted = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        # One explicit iterator over the inner stream so ``aclose`` can resume it.
        self._iterator = self._inner.__aiter__()
        while True:
            try:
                chunk = await self._iterator.__anext__()
            except StopAsyncIteration:
                self._exhausted = True
                return
            if chunk:
                self._tail = (self._tail + chunk)[-_TAIL_KEEP:]
            yield chunk

    def _finished_sse(self) -> bool:
        return self._tail.rstrip().endswith(_SSE_DONE)

    async def _drain(self, iterator: AsyncIterator[bytes]) -> None:
        drained = 0
        async with asyncio.timeout(_DRAIN_TIMEOUT_SECONDS):
            while drained <= _DRAIN_MAX_BYTES:
                try:
                    chunk = await iterator.__anext__()
                except StopAsyncIteration:
                    self._exhausted = True
                    return
                drained += len(chunk)

    async def aclose(self) -> None:
        iterator = self._iterator
        try:
            if iterator is not None and not self._exhausted and self._finished_sse():
                try:
                    await self._drain(iterator)
                except Exception:  # noqa: BLE001 - timeout/transport error: close as before
                    pass
        finally:
            # Fully read => httpcore returns the connection to the pool;
            # otherwise this closes it, exactly as without the wrapper.
            await self._inner.aclose()


class _LoopScopedTransport(httpx.AsyncBaseTransport):
    """One ``httpx.AsyncHTTPTransport`` (connection pool) per running event loop."""

    def __init__(self, **transport_kwargs: Any) -> None:
        self._kwargs = transport_kwargs
        self._pools: WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncHTTPTransport] = (
            WeakKeyDictionary()
        )
        self._lock = RLock()

    def _pool(self) -> httpx.AsyncHTTPTransport:
        loop = asyncio.get_running_loop()
        with self._lock:
            pool = self._pools.get(loop)
            if pool is None:
                pool = httpx.AsyncHTTPTransport(**self._kwargs)
                self._pools[loop] = pool
            return pool

    def has_pool_for_running_loop(self) -> bool:
        with self._lock:
            return asyncio.get_running_loop() in self._pools

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._pool().handle_async_request(request)
        stream = response.stream
        if isinstance(stream, httpx.AsyncByteStream):
            response.stream = _TailDrainingStream(stream)
        return response

    async def aclose(self) -> None:
        """Retire only the running loop's pool; other loops keep theirs."""
        loop = asyncio.get_running_loop()
        with self._lock:
            pool = self._pools.pop(loop, None)
        if pool is not None:
            await pool.aclose()


class _ProviderSession(httpx.AsyncClient):
    """The shared session. ``aclose`` retires this loop's pool but never the session.

    LiteLLM caches SDK clients process-wide; any of them (or legacy test cleanup)
    may call ``close()``, which closes the borrowed ``http_client``. Marking the
    shared session closed would break every other cached SDK client, so closing
    only releases the calling loop's connections and the session stays usable.
    """

    def __init__(self) -> None:
        from openai import DEFAULT_CONNECTION_LIMITS

        self._loop_transport = _LoopScopedTransport(limits=DEFAULT_CONNECTION_LIMITS)
        # Mirror the SDK's default client: redirects followed; per-request
        # timeouts are always supplied by the SDK (LiteLLM passes ``timeout``).
        super().__init__(transport=self._loop_transport, follow_redirects=True)

    async def aclose(self) -> None:
        await self._loop_transport.aclose()


_session: _ProviderSession | None = None
_session_lock = RLock()


def provider_session() -> httpx.AsyncClient:
    """Return the process-wide shared session (created on first use)."""
    global _session
    with _session_lock:
        if _session is None:
            _session = _ProviderSession()
        return _session


def is_provider_session(candidate: object) -> bool:
    return candidate is not None and candidate is _session


def install_provider_session() -> None:
    """Point ``litellm.aclient_session`` at the shared session unless one is set.

    Idempotent and cheap; called right before each LiteLLM dispatch. A session
    configured elsewhere is borrowed, never replaced.
    """
    import litellm  # lazy: keep the litellm import inside app/llm/

    # ``getattr``: a stand-in LiteLLM module (test doubles, a slimmed build) may
    # not define the attribute; installing must never break the dispatch itself.
    if getattr(litellm, "aclient_session", None) is None:
        litellm.aclient_session = provider_session()


async def aclose_provider_session() -> None:
    """Close the running loop's pooled provider connections (other loops untouched)."""
    session = _session
    if session is not None:
        await session.aclose()
