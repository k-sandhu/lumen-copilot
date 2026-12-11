"""ObjectStore reuses one long-lived S3 client per event loop (issue #528).

Before #528 every adapter operation entered a fresh ``aioboto3`` client — a new
botocore service-model load, endpoint resolver and aiohttp connection pool per
``put``/``get``/``presign`` — so every object-store call paid client-construction
and a cold TCP/TLS connection. These tests pin the new contract:

* N operations on one loop build **one** client (per endpoint), shared across
  ``ObjectStore`` instances (chat composition builds a store per turn).
* Concurrent first use on a loop still builds exactly one client.
* A client belongs to the loop that opened it (#140): another loop gets its own,
  and ``aclose_object_store_clients`` retires only the running loop's clients —
  wired into :func:`app.tasks.runner.run_task` and the app lifespan.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import app.storage.object_store as object_store_module
from app.core.config import Settings
from app.storage import ObjectStore, aclose_object_store_clients
from app.tasks.runner import run_task


def _settings(**overrides: object) -> Settings:
    kwargs: dict[str, object] = {
        "_env_file": None,
        "ENVIRONMENT": "test",
        "DATABASE_URL": "postgresql+asyncpg://u:p@localhost:5432/db",
        "REDIS_URL": "redis://localhost:6379/0",
        "CELERY_BROKER_URL": "redis://localhost:6379/1",
        "CELERY_RESULT_BACKEND": "redis://localhost:6379/2",
        "S3_ENDPOINT_URL": "http://minio.invalid:9000",
        "S3_ACCESS_KEY": "key",
        "S3_SECRET_KEY": "secret",
        "S3_BUCKET": "unit-bucket",
        "UPLOAD_ALLOWED_CONTENT_TYPES": "text/plain,application/pdf",
        "MAX_UPLOAD_BYTES": 100,
        "S3_PRESIGN_TTL_SECONDS": 120,
    }
    kwargs.update(overrides)
    return Settings(**kwargs)  # type: ignore[arg-type]


class _FakeClient:
    """Stands in for an entered aiobotocore S3 client."""

    def __init__(self, endpoint_url: str) -> None:
        self.endpoint_url = endpoint_url
        self.loop = asyncio.get_running_loop()
        self.closed = False
        self.calls: list[str] = []

    def _check(self) -> None:
        if self.closed or self.loop is not asyncio.get_running_loop():
            raise RuntimeError("client used after close / from a foreign loop")

    async def put_object(self, **kwargs: Any) -> dict[str, Any]:
        self._check()
        self.calls.append("put_object")
        return {}

    async def delete_object(self, **kwargs: Any) -> dict[str, Any]:
        self._check()
        self.calls.append("delete_object")
        return {}

    async def head_object(self, **kwargs: Any) -> dict[str, Any]:
        self._check()
        self.calls.append("head_object")
        return {"ContentLength": 3, "ContentType": "text/plain", "Metadata": {}}

    async def list_buckets(self) -> dict[str, Any]:
        self._check()
        self.calls.append("list_buckets")
        return {}

    async def generate_presigned_url(self, op: str, **kwargs: Any) -> str:
        self._check()
        self.calls.append("generate_presigned_url")
        return f"{self.endpoint_url}/signed"


class _FakeClientContext:
    def __init__(self, registry: _Registry, endpoint_url: str) -> None:
        self._registry = registry
        self._endpoint_url = endpoint_url
        self._client: _FakeClient | None = None

    async def __aenter__(self) -> _FakeClient:
        # Yield to the loop like real client construction does, so concurrent
        # first users genuinely interleave inside the creation window.
        await asyncio.sleep(0)
        self._client = _FakeClient(self._endpoint_url)
        self._registry.clients.append(self._client)
        return self._client

    async def __aexit__(self, *exc: object) -> None:
        assert self._client is not None
        assert asyncio.get_running_loop() is self._client.loop, "closed from a foreign loop"
        self._client.closed = True


class _Registry:
    def __init__(self) -> None:
        self.sessions = 0
        self.clients: list[_FakeClient] = []


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> _Registry:
    reg = _Registry()

    class _FakeSession:
        def __init__(self) -> None:
            reg.sessions += 1

        def client(self, service: str, **kwargs: Any) -> _FakeClientContext:
            assert service == "s3"
            return _FakeClientContext(reg, kwargs["endpoint_url"])

    monkeypatch.setattr(object_store_module.aioboto3, "Session", _FakeSession)
    return reg


async def test_many_operations_build_one_client(registry: _Registry) -> None:
    store = ObjectStore(_settings())
    store._bootstrap_ready = True
    try:
        for i in range(5):
            stored = await store.put("tenant-a", f"doc {i}".encode(), "text/plain", "a.txt")
            await store.head("tenant-a", stored.key)
            await store.delete("tenant-a", stored.key)
        await store.ping()
        # No public endpoint configured: presigning reuses the internal client.
        await store.presign_get("tenant-a", "tenant-a/abc/a.txt")

        assert len(registry.clients) == 1
        assert registry.sessions == 1
        assert not registry.clients[0].closed
        assert len(registry.clients[0].calls) == 17
    finally:
        await aclose_object_store_clients()


async def test_store_instances_on_one_loop_share_the_client(registry: _Registry) -> None:
    # Chat composition and Celery tasks build an ObjectStore per turn/run.
    try:
        for _ in range(4):
            await ObjectStore(_settings()).put("tenant-a", b"x", "text/plain", "a.txt")
        assert len(registry.clients) == 1
    finally:
        await aclose_object_store_clients()


async def test_public_presign_endpoint_gets_its_own_single_client(registry: _Registry) -> None:
    store = ObjectStore(_settings(S3_PUBLIC_ENDPOINT_URL="https://files.example.test"))
    try:
        urls = [await store.presign_get("tenant-a", "tenant-a/abc/a.txt") for _ in range(5)]
        await store.put("tenant-a", b"x", "text/plain", "a.txt")
        await store.put("tenant-a", b"y", "text/plain", "b.txt")

        assert {c.endpoint_url for c in registry.clients} == {
            "https://files.example.test",
            "http://minio.invalid:9000",
        }
        assert len(registry.clients) == 2
        # Signing still binds to the public host (#241), never the internal one.
        assert all(url.startswith("https://files.example.test/") for url in urls)
    finally:
        await aclose_object_store_clients()


async def test_concurrent_first_use_builds_exactly_one_client(registry: _Registry) -> None:
    store = ObjectStore(_settings())
    try:
        await asyncio.gather(
            *(store.put("tenant-a", f"{i}".encode(), "text/plain", "a.txt") for i in range(20))
        )
        assert len(registry.clients) == 1
        assert len(registry.clients[0].calls) == 20
    finally:
        await aclose_object_store_clients()


async def test_aclose_retires_the_client_and_next_use_rebuilds(registry: _Registry) -> None:
    store = ObjectStore(_settings())
    await store.put("tenant-a", b"x", "text/plain", "a.txt")
    await aclose_object_store_clients()
    assert registry.clients[0].closed

    await store.put("tenant-a", b"y", "text/plain", "a.txt")
    assert len(registry.clients) == 2
    assert not registry.clients[1].closed
    await aclose_object_store_clients()
    assert registry.clients[1].closed
    # Idempotent: nothing left to close.
    await aclose_object_store_clients()


async def test_failed_operation_keeps_the_client_for_reuse(registry: _Registry) -> None:
    store = ObjectStore(_settings())
    try:
        await store.put("tenant-a", b"x", "text/plain", "a.txt")
        client = registry.clients[0]

        async def boom(**kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("provider blew up")

        client.put_object = boom  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            await store.put("tenant-a", b"y", "text/plain", "a.txt")
        await store.delete("tenant-a", "tenant-a/abc/a.txt")
        assert registry.clients == [client]
        assert not client.closed
    finally:
        await aclose_object_store_clients()


def test_each_task_loop_owns_and_retires_its_own_client(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Celery runs every task on a fresh asyncio.run loop via run_task (#140)."""

    async def no_io() -> None:
        pass

    monkeypatch.setattr("app.tasks.runner.dispose_engine", no_io)

    async def task() -> None:
        store = ObjectStore(_settings())
        await store.put("tenant-a", b"x", "text/plain", "a.txt")
        await ObjectStore(_settings()).delete("tenant-a", "tenant-a/abc/a.txt")

    run_task(task())
    run_task(task())

    assert len(registry.clients) == 2
    assert registry.clients[0].loop is not registry.clients[1].loop
    # run_task closed each client on the loop that opened it.
    assert all(client.closed for client in registry.clients)


async def test_app_lifespan_retires_object_store_clients(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI

    import app.main as main

    async def no_io(*args: Any, **kwargs: Any) -> None:
        pass

    monkeypatch.setattr(main, "get_object_store", lambda: ObjectStore(_settings()))
    monkeypatch.setattr(ObjectStore, "ensure_bucket", no_io)
    monkeypatch.setattr(main, "provision_embedding_contract", no_io)
    monkeypatch.setattr(main, "_drain_answer_tasks", no_io)
    for name in (
        "aclose_embedding_clients",
        "aclose_search_store",
        "aclose_backplane",
        "aclose_async_rate_limit_pools",
        "aclose_sandbox_accounting_pools",
        "dispose_engine",
    ):
        monkeypatch.setattr(main, name, no_io)
    app = FastAPI()
    app.state.settings = _settings()
    async with main.lifespan(app):
        await ObjectStore(_settings()).put("tenant-a", b"x", "text/plain", "a.txt")
        assert registry.clients
        assert not any(client.closed for client in registry.clients)
    assert registry.clients
    assert all(client.closed for client in registry.clients)
