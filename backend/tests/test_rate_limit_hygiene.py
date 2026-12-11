"""Rate-limiter pool hygiene + outage labelling (#550, #878). All offline.

Two follow-ups from reviewing the pooled async limiter (#527 / PR #544):

* **Pool hygiene (#550).** A client that raised ``RedisError`` is retired from
  the pool, but was only *dropped* — never closed — so every failure during an
  outage orphaned a client and its connections until garbage collection. The
  pooled (non-injected) failure path also had no test at all; the existing
  fail-open test drives the injected-factory branch only.
* **Outage labelling (#878).** One class backs four limiters (connector sync,
  run enqueue, MCP egress, web search), but every fail-open outage logged
  ``source_sync.rate_limit_unavailable`` — an MCP or web-search outage read as a
  connector-sync one.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import redis

import app.tasks.rate_limit as rl
from app.tasks.rate_limit import RedisFixedWindowRateLimiter

_URL = "redis://localhost:6379/0"


class _Client:
    """An async Redis stand-in that can fail on ``eval`` and/or on ``aclose``."""

    def __init__(self, *, fail: bool = False, close_fails: bool = False) -> None:
        self.fail = fail
        self.close_fails = close_fails
        self.closed = False
        self.evals = 0

    async def eval(self, script: str, numkeys: int, key: str, seconds: str) -> int:
        self.evals += 1
        if self.fail:
            raise redis.ConnectionError("counter store unreachable")
        return 1

    async def aclose(self) -> None:
        if self.close_fails:
            raise redis.ConnectionError("close failed too")
        self.closed = True


class _Pool:
    """What the patched ``from_url`` builds: ``plan`` first, then healthy clients."""

    def __init__(self) -> None:
        self.plan: list[_Client] = []
        self.built: list[_Client] = []

    def from_url(self, _url: str, **_kwargs: object) -> _Client:
        client = self.plan.pop(0) if self.plan else _Client()
        self.built.append(client)
        return client


@pytest.fixture
def pooled(monkeypatch: pytest.MonkeyPatch) -> _Pool:
    """Route the REAL (non-injected) pooled path to ``_Client`` fakes."""
    pool = _Pool()
    monkeypatch.setattr(rl.aioredis, "from_url", pool.from_url)
    monkeypatch.setattr(rl, "_ASYNC_POOLS", {})
    return pool


class _LogRecorder:
    """Records every ``_log.<method>(event, **kw)`` call on the limiter module.

    The module logger is PATCHED, not captured: ``configure_logging`` sets
    ``cache_logger_on_first_use=True``, so once any earlier test in the full
    suite has logged through ``rl._log`` the proxy is bound to the real
    processor chain and ``structlog.testing.capture_logs`` sees nothing —
    order-dependent. Patching the module attribute is order-immune (same
    pattern as ``test_chat_runtime._KpiLogRecorder``).
    """

    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    def __getattr__(self, method: str) -> object:
        def _record(event: str, **kw: object) -> None:
            self.events.append({"method": method, "event": event, **kw})

        return _record

    def outages(self) -> list[dict[str, object]]:
        return [e for e in self.events if str(e["event"]).endswith("rate_limit_unavailable")]


@pytest.fixture
def log_rec(monkeypatch: pytest.MonkeyPatch) -> _LogRecorder:
    recorder = _LogRecorder()
    monkeypatch.setattr(rl, "_log", recorder)
    return recorder


def _limiter(key_prefix: str | None = None, **kwargs: object) -> RedisFixedWindowRateLimiter:
    extra = {"key_prefix": key_prefix} if key_prefix is not None else {}
    return RedisFixedWindowRateLimiter(
        _URL,
        max_per_window=100,
        window_seconds=60,
        **extra,  # type: ignore[arg-type]
        **kwargs,  # type: ignore[arg-type]
    )


# --- #550: pool hygiene ------------------------------------------------------


async def test_pooled_failure_fails_open_evicts_and_closes_the_dead_client(
    pooled: _Pool,
) -> None:
    """The real pooled path: fail open, evict, CLOSE, and rebuild on next use."""
    pooled.plan.append(_Client(fail=True))
    loop = asyncio.get_running_loop()

    assert await _limiter().try_acquire_async(uuid.uuid4()) is True  # fail-open
    dead = pooled.built[0]
    assert (_URL, loop) not in rl._ASYNC_POOLS  # evicted...
    assert dead.closed is True  # ...and released, not orphaned until GC

    assert await _limiter().try_acquire_async(uuid.uuid4()) is True
    assert len(pooled.built) == 2 and pooled.built[1].evals == 1  # a fresh client serves
    assert rl._ASYNC_POOLS[(_URL, loop)] is pooled.built[1]
    assert pooled.built[1].closed is False
    await rl.aclose_async_rate_limit_pools()


async def test_repeated_outage_failures_never_leave_an_unclosed_client(
    pooled: _Pool,
) -> None:
    """An outage is many failures in a row; each retired client must be closed."""
    for _ in range(4):
        pooled.plan.append(_Client(fail=True))
        assert await _limiter().try_acquire_async(uuid.uuid4()) is True

    assert len(pooled.built) == 4
    assert all(client.closed for client in pooled.built)
    assert rl._ASYNC_POOLS == {}


async def test_a_failing_close_on_retirement_still_fails_open(pooled: _Pool) -> None:
    """Closing the dead client is best-effort: its own failure must not escape."""
    pooled.plan.append(_Client(fail=True, close_fails=True))

    assert await _limiter().try_acquire_async(uuid.uuid4()) is True
    assert rl._ASYNC_POOLS == {}


async def test_a_failing_injected_client_is_closed_and_the_global_one_is_not(
    pooled: _Pool,
) -> None:
    """Retirement closes exactly the client that failed — never the shared one."""
    healthy = _limiter()
    await healthy.try_acquire_async(uuid.uuid4())
    installed = rl._ASYNC_POOLS[(_URL, asyncio.get_running_loop())]

    injected: list[_Client] = []

    def _factory() -> _Client:
        injected.append(_Client(fail=True))
        return injected[-1]

    failing = _limiter(async_client_factory=_factory)
    assert await failing.try_acquire_async(uuid.uuid4()) is True

    assert injected[0].closed is True
    assert installed.closed is False
    assert rl._ASYNC_POOLS[(_URL, asyncio.get_running_loop())] is installed
    await rl.aclose_async_rate_limit_pools()


# --- #878: the outage event names the limiter that failed open --------------


@pytest.mark.parametrize(
    ("key_prefix", "event"),
    [
        (None, "source_sync.rate_limit_unavailable"),  # default keyspace: unchanged
        ("lumen:ratelimit:mcp", "mcp.rate_limit_unavailable"),
        ("lumen:ratelimit:run", "run.rate_limit_unavailable"),
        ("lumen:ratelimit:web_search", "web_search.rate_limit_unavailable"),
    ],
)
async def test_async_outage_event_names_the_limiter(
    pooled: _Pool, log_rec: _LogRecorder, key_prefix: str | None, event: str
) -> None:
    pooled.plan.append(_Client(fail=True))
    assert await _limiter(key_prefix).try_acquire_async(uuid.uuid4()) is True

    outages = log_rec.outages()
    assert [e["event"] for e in outages] == [event]
    assert outages[0]["method"] == "warning"
    assert outages[0]["error"] == "ConnectionError"


@pytest.mark.parametrize(
    ("key_prefix", "event"),
    [
        (None, "source_sync.rate_limit_unavailable"),
        ("lumen:ratelimit:mcp", "mcp.rate_limit_unavailable"),
    ],
)
def test_sync_outage_event_names_the_limiter(
    monkeypatch: pytest.MonkeyPatch, log_rec: _LogRecorder, key_prefix: str | None, event: str
) -> None:
    def _unreachable(*_args: object, **_kwargs: object) -> object:
        raise redis.ConnectionError("counter store unreachable")

    monkeypatch.setattr(rl.redis.Redis, "from_url", _unreachable)
    assert _limiter(key_prefix).try_acquire(uuid.uuid4()) is True

    outages = log_rec.outages()
    assert [e["event"] for e in outages] == [event]
    assert outages[0]["method"] == "warning"
