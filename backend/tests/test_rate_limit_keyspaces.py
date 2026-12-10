"""Each per-tenant limiter counts in its OWN Redis keyspace (#549, risk:security).

The fixed-window limiter (``tasks/rate_limit.py``) is reused by four callers —
connector sync, scheduled-run enqueue, MCP egress, and the ``web_search`` tool —
each with its own configured budget and window. They share one Redis, so the
only thing keeping their counters apart is the key prefix. ``web_search`` used to
fall through to the default (connector-sync) prefix, so a chatty chat turn spent
the tenant's sync budget and a busy sync starved web search, and whichever
limiter hit first armed the other's TTL with the wrong window length.

These tests build the limiters through the **production builders** (not a
hand-rolled limiter) and drive them against one shared in-memory Redis, so a
builder that forgets its prefix fails here. All offline.
"""

from __future__ import annotations

import importlib
import uuid
from typing import Any

import pytest

import app.tasks.rate_limit as rl
from app.core.config import Settings
from app.search_web.service import build_web_search_service
from app.services import mcp_servers_service
from app.tasks import scheduler
from app.tasks.rate_limit import RedisFixedWindowRateLimiter

# ``app.tasks`` re-exports the task object as ``sync_source``; load the module.
sync_mod = importlib.import_module("app.tasks.sync_source")

_BASE_ENV = {
    "DATABASE_URL": "postgresql+asyncpg://t:t@localhost/t",
    "REDIS_URL": "redis://localhost",
    "CELERY_BROKER_URL": "redis://localhost",
    "CELERY_RESULT_BACKEND": "redis://localhost",
    "S3_ENDPOINT_URL": "http://localhost:9000",
    "S3_ACCESS_KEY": "t",
    "S3_SECRET_KEY": "tt",
    "S3_BUCKET": "b",
}


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **_BASE_ENV, **overrides)  # type: ignore[arg-type]


class _SharedAsyncRedis:
    """One in-memory Redis shared by every pooled client (as the real one is)."""

    store: dict[str, int] = {}
    ttl: dict[str, int] = {}

    async def eval(self, script: str, numkeys: int, key: str, seconds: int | str) -> int:
        assert numkeys == 1
        count = self.store[key] = self.store.get(key, 0) + 1
        if count == 1:
            self.ttl[key] = int(seconds)
        return count

    async def aclose(self) -> None:
        return None


@pytest.fixture
def shared_redis(monkeypatch: pytest.MonkeyPatch) -> type[_SharedAsyncRedis]:
    _SharedAsyncRedis.store = {}
    _SharedAsyncRedis.ttl = {}
    monkeypatch.setattr(rl.aioredis, "from_url", lambda _url, **_kw: _SharedAsyncRedis())
    monkeypatch.setattr(rl, "_ASYNC_POOLS", {})
    return _SharedAsyncRedis


def _web_search_limiter(settings: Settings, tenant: uuid.UUID) -> Any:
    service = build_web_search_service(settings, tenant_id=tenant, client=object())  # type: ignore[arg-type]
    return service._rate_limiter


def _production_limiters(settings: Settings, tenant: uuid.UUID) -> dict[str, Any]:
    return {
        "source_sync": sync_mod._build_rate_limiter(settings),
        "run": scheduler._run_rate_limiter(settings),
        "web_search": _web_search_limiter(settings, tenant),
        "mcp": RedisFixedWindowRateLimiter(
            settings.redis_url,
            max_per_window=settings.mcp_rate_max_per_window,
            window_seconds=settings.mcp_rate_window_seconds,
            key_prefix=mcp_servers_service._MCP_RATE_KEY_PREFIX,
        ),
    }


async def test_exhausting_web_search_does_not_throttle_connector_sync(
    shared_redis: type[_SharedAsyncRedis],
) -> None:
    """The #549 regression: spending the web-search window leaves sync untouched."""
    settings = _settings(WEB_SEARCH_RATE_MAX_PER_WINDOW=2, SOURCE_SYNC_RATE_MAX_PER_WINDOW=2)
    tenant = uuid.uuid4()
    web = _web_search_limiter(settings, tenant)
    sync = sync_mod._build_rate_limiter(settings)

    assert [await web.try_acquire_async(tenant) for _ in range(2)] == [True, True]
    assert await web.try_acquire_async(tenant) is False  # web window exhausted

    # The connector-sync budget is still whole — it was never debited.
    assert [await sync.try_acquire_async(tenant) for _ in range(2)] == [True, True]
    assert await sync.try_acquire_async(tenant) is False


async def test_exhausting_connector_sync_does_not_throttle_web_search(
    shared_redis: type[_SharedAsyncRedis],
) -> None:
    """And the reverse: a busy sync tenant can still search the web."""
    settings = _settings(WEB_SEARCH_RATE_MAX_PER_WINDOW=2, SOURCE_SYNC_RATE_MAX_PER_WINDOW=2)
    tenant = uuid.uuid4()
    web = _web_search_limiter(settings, tenant)
    sync = sync_mod._build_rate_limiter(settings)

    for _ in range(3):
        await sync.try_acquire_async(tenant)
    assert await sync.try_acquire_async(tenant) is False

    assert await web.try_acquire_async(tenant) is True


async def test_each_limiter_arms_its_own_window_length(
    shared_redis: type[_SharedAsyncRedis],
) -> None:
    """With a shared key, whichever limiter hit first set the TTL for both."""
    settings = _settings(WEB_SEARCH_RATE_WINDOW_SECONDS=11, SOURCE_SYNC_RATE_WINDOW_SECONDS=97)
    tenant = uuid.uuid4()

    await _web_search_limiter(settings, tenant).try_acquire_async(tenant)
    await sync_mod._build_rate_limiter(settings).try_acquire_async(tenant)

    assert sorted(shared_redis.ttl.values()) == [11, 97]


async def test_every_production_limiter_counts_in_a_distinct_keyspace(
    shared_redis: type[_SharedAsyncRedis],
) -> None:
    """One admission per production limiter writes four different keys.

    Guards the whole family, so the next limiter that forgets ``key_prefix``
    (and silently lands in the connector-sync default) fails here too.
    """
    settings = _settings()
    tenant = uuid.uuid4()

    for limiter in _production_limiters(settings, tenant).values():
        await limiter.try_acquire_async(tenant)

    assert len(shared_redis.store) == 4
    assert all(count == 1 for count in shared_redis.store.values())
    assert "lumen:ratelimit:web_search:" + str(tenant) in shared_redis.store
