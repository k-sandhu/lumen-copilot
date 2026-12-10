"""Provider keep-alive across streamed model turns (#854).

A loopback HTTP/1.1 server serves legal chunked SSE whose chunked terminator
arrives after ``data: [DONE]``. The pinned OpenAI SDK stops at ``[DONE]`` and
closes the response with that terminator unread, so httpcore used to discard
the connection and every model turn paid a fresh TCP(+TLS) handshake. These
tests drive the real gateway -> LiteLLM -> OpenAI SDK -> httpx path (no
provider, no network beyond 127.0.0.1) and pin:

* N streamed turns on one loop share ONE connection,
* each request still carries its own per-call credentials (pool shared,
  credentials never),
* a stream abandoned before ``[DONE]`` (cancellation/error) closes promptly and
  is never drained,
* the drain is bounded: a late tail falls back to the old behaviour,
* the loop's pool is retired by the task runner's teardown hook.
"""

from __future__ import annotations

import json
import select
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from app.domain.llm import ChatMessage, Role
from app.llm import LLMGateway
from app.tasks.runner import run_task
from tests.test_llm_gateway import _settings


@dataclass
class _Server:
    url: str
    tail_delay: float = 0.0
    stall_after_first_chunk: float = 0.0
    requests: list[tuple[tuple[str, int], str]] = field(default_factory=list)
    connections: list[tuple[str, int]] = field(default_factory=list)
    closed: list[tuple[str, int]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def distinct_connections(self) -> int:
        with self.lock:
            return len({address for address, _ in self.requests})

    def wait_closed(self, count: int, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if len(self.closed) >= count:
                    return True
            time.sleep(0.01)
        return False


def _sse(payload: dict[str, Any]) -> bytes:
    return ("data: " + json.dumps(payload) + "\n\n").encode()


def _chunk(text: str) -> dict[str, Any]:
    return {
        "id": "loopback",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "synthetic",
        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
    }


def _final() -> dict[str, Any]:
    return {
        "id": "loopback",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "synthetic",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }


@contextmanager
def loopback_server() -> Iterator[_Server]:
    """Serve chunked SSE on 127.0.0.1; records connections, requests, closes."""
    state = _Server(url="")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:
            pass

        def setup(self) -> None:
            super().setup()
            with state.lock:
                state.connections.append(self.client_address)

        def finish(self) -> None:
            try:
                super().finish()
            finally:
                with state.lock:
                    state.closed.append(self.client_address)

        def handle(self) -> None:
            try:
                super().handle()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                pass

        def _write_chunk(self, data: bytes) -> None:
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            self.wfile.flush()

        def do_POST(self) -> None:  # noqa: N802 — http.server hook name
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            with state.lock:
                state.requests.append((self.client_address, self.headers.get("Authorization", "")))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                self._write_chunk(_sse(_chunk("ok")))
                if state.stall_after_first_chunk:
                    # Never reaches [DONE]: wait (bounded) for the client to hang up.
                    deadline = time.monotonic() + state.stall_after_first_chunk
                    while time.monotonic() < deadline:
                        readable, _, _ = select.select([self.connection], [], [], 0.01)
                        if readable and not self.connection.recv(1, socket.MSG_PEEK):
                            break
                    self.close_connection = True
                    return
                self._write_chunk(_sse(_final()) + b"data: [DONE]\n\n")
                # A legal chunked HTTP tail that arrives after the SSE terminal.
                if state.tail_delay:
                    time.sleep(state.tail_delay)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    state.url = f"http://127.0.0.1:{httpd.server_port}/api/v1"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.fixture
def server() -> Iterator[_Server]:
    with loopback_server() as state:
        yield state


@pytest.fixture
def offline_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``run_task``'s DB/Redis teardown off the network."""

    async def no_io() -> None:
        pass

    monkeypatch.setattr("app.tasks.runner.dispose_engine", no_io)
    monkeypatch.setattr("app.tasks.rate_limit.aclose_async_rate_limit_pools", no_io)


_MODEL = "openrouter/synthetic/model"


async def _turn(gateway: LLMGateway, server: _Server, api_key: str) -> str:
    text: list[str] = []
    async for event in gateway.stream_tools(
        [ChatMessage(role=Role.USER, content="synthetic")],
        tools=[],
        model=_MODEL,
        api_key=api_key,
        api_base=server.url,
    ):
        if event.text:
            text.append(event.text)
    return "".join(text)


@pytest.mark.parametrize("tail_delay", [0.0, 0.03])
def test_streamed_turns_share_one_connection_with_per_request_credentials(
    server: _Server, offline_runner: None, tail_delay: float
) -> None:
    server.tail_delay = tail_delay

    async def answer() -> list[str]:
        gateway = LLMGateway(_settings())
        # Two tenants' provider routes to the same host, then a third turn.
        return [
            await _turn(gateway, server, "tenant-a-key"),
            await _turn(LLMGateway(_settings()), server, "tenant-b-key"),
            await _turn(gateway, server, "tenant-a-key"),
        ]

    assert run_task(answer()) == ["ok", "ok", "ok"]
    assert [auth for _, auth in server.requests] == [
        "Bearer tenant-a-key",
        "Bearer tenant-b-key",
        "Bearer tenant-a-key",
    ]
    assert server.distinct_connections() == 1, server.requests
    # The task loop's teardown retired its pool: the server saw the close.
    assert server.wait_closed(1)


def test_abandoned_stream_closes_promptly_without_drain(
    server: _Server, offline_runner: None
) -> None:
    server.stall_after_first_chunk = 3.0

    async def abandon() -> float:
        gateway = LLMGateway(_settings())
        stream = gateway.stream_tools(
            [ChatMessage(role=Role.USER, content="synthetic")],
            tools=[],
            model=_MODEL,
            api_key="tenant-a-key",
            api_base=server.url,
        )
        first = await stream.__anext__()
        assert first.text == "ok", first
        started = time.monotonic()
        await stream.aclose()  # the consumer's Stop / error path
        return time.monotonic() - started

    elapsed = run_task(abandon())
    assert elapsed < 0.5, f"abandoned stream took {elapsed:.3f}s to close"
    assert server.wait_closed(1, timeout=1.0)


def test_late_tail_drain_is_bounded_and_falls_back_to_a_new_connection(
    server: _Server, offline_runner: None
) -> None:
    async def turns() -> list[float]:
        gateway = LLMGateway(_settings())
        # Warm this loop first: its first provider call carries one-off setup.
        assert await _turn(gateway, server, "tenant-a-key") == "ok"
        server.tail_delay = 1.5
        durations = []
        for _ in range(2):
            started = time.monotonic()
            assert await _turn(gateway, server, "tenant-a-key") == "ok"
            durations.append(time.monotonic() - started)
        return durations

    durations = run_task(turns())
    # The 50 ms drain budget is far below the 1.5 s tail: no turn waits for it.
    assert all(d < 1.0 for d in durations), durations
    # Warm-up + first late turn share a connection; the late tail then costs
    # that connection (the pre-#854 behaviour), so the last turn opens another.
    assert server.distinct_connections() == 2, server.requests


def test_vendor_close_does_not_retire_the_shared_session(
    server: _Server, offline_runner: None
) -> None:
    from app.llm import aclose_litellm_clients

    async def turns() -> list[str]:
        gateway = LLMGateway(_settings())
        first = await _turn(gateway, server, "tenant-a-key")
        # Legacy cleanup closes LiteLLM's cached SDK clients, which borrow the
        # shared session; the session must stay usable for the next call.
        await aclose_litellm_clients()
        second = await _turn(gateway, server, "tenant-a-key")
        return [first, second]

    assert run_task(turns()) == ["ok", "ok"]


def test_pool_is_per_event_loop(server: _Server, offline_runner: None) -> None:
    async def one_turn() -> str:
        return await _turn(LLMGateway(_settings()), server, "tenant-a-key")

    assert run_task(one_turn()) == "ok"
    assert run_task(one_turn()) == "ok"
    # Each task loop opened (and retired) its own connection.
    assert server.distinct_connections() == 2
    assert server.wait_closed(2)


def test_foreign_session_is_borrowed_not_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import litellm

    from app.llm.provider_http import install_provider_session

    sentinel: Any = object()
    monkeypatch.setattr(litellm, "aclient_session", sentinel)
    install_provider_session()
    assert litellm.aclient_session is sentinel


def test_install_tolerates_a_litellm_without_a_session_attribute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stand-in LiteLLM module (e.g. the conformance CLI's fake) must not break dispatch."""
    import sys
    import types

    from app.llm.provider_http import install_provider_session, is_provider_session

    stand_in = types.SimpleNamespace(acompletion=None)
    monkeypatch.setitem(sys.modules, "litellm", stand_in)
    install_provider_session()
    assert is_provider_session(stand_in.aclient_session)
