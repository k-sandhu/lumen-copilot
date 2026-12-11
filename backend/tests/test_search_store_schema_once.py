"""#871: ``ensure_index`` stops issuing schema requests once the index is known good.

Every ingestion (and every connector-sync document) builds a fresh
:class:`OpenSearchStore`, so the per-instance latch never carried over and each
document paid ``HEAD`` + ``GET _mapping`` + ``PUT _mapping`` + ``PUT`` pipeline;
the two PUTs are cluster-state update tasks on the master. Now:

* a store that builds its own client (``from_settings``) reuses a bounded,
  process-wide record that this exact schema was verified, so later stores
  issue no schema request at all; and
* when it does verify, the steady state is read-only — the mapping and the
  pipeline are written only when they actually differ.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

import app.search.store as store_module
from app.core.errors import DependencyError
from app.search import OpenSearchStore

_DIMS = 8
_FINGERPRINT = "f" * 64
_BASE = "http://opensearch.test:9200"
_INDEX = "lumen-test"
_PIPELINE = f"{_INDEX}-hybrid"


class _Engine:
    """Index/pipeline-aware engine double that records every request."""

    def __init__(self) -> None:
        self.mapping: dict[str, Any] = store_module._index_body(_DIMS, _FINGERPRINT)["mappings"]
        self.pipeline: dict[str, Any] | None = store_module._pipeline_body()
        self.exists = True
        self.requests: list[tuple[str, str]] = []

    def writes(self) -> list[tuple[str, str]]:
        return [
            request for request in self.requests if request[0] != "GET" and request[0] != "HEAD"
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.requests.append((method, path))
        if method == "HEAD":
            return httpx.Response(200 if self.exists else 404)
        if method == "GET" and path == f"/{_INDEX}/_mapping":
            return httpx.Response(200, json={_INDEX: {"mappings": self.mapping}})
        if method == "GET" and path == f"/_search/pipeline/{_PIPELINE}":
            if self.pipeline is None:
                return httpx.Response(404, json={"error": "not found", "status": 404})
            return httpx.Response(200, json={_PIPELINE: self.pipeline})
        if method == "PUT" and path == f"/{_INDEX}/_mapping":
            body = json.loads(request.content)
            self.mapping["properties"].update(body["properties"])
            return httpx.Response(200, json={"acknowledged": True})
        if method == "PUT" and path == f"/_search/pipeline/{_PIPELINE}":
            self.pipeline = json.loads(request.content)
            return httpx.Response(200, json={"acknowledged": True})
        if method == "PUT" and path == f"/{_INDEX}":
            self.mapping = json.loads(request.content)["mappings"]
            self.exists = True
            return httpx.Response(200, json={"acknowledged": True, "shards_acknowledged": True})
        if method == "POST" and path == f"/{_INDEX}/_refresh":
            return httpx.Response(500, json={"error": "boom"})
        raise AssertionError(f"unexpected request {method} {path}")  # pragma: no cover


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Engine]:
    """Route every store-owned client to the engine double; reset the record."""
    double = _Engine()
    real_client = httpx.AsyncClient

    def owned_client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(double), **kwargs)

    monkeypatch.setattr(store_module.httpx, "AsyncClient", owned_client)
    store_module.forget_verified_schemas()
    yield double
    store_module.forget_verified_schemas()


def _owned_store(*, fingerprint: str = _FINGERPRINT) -> OpenSearchStore:
    """What ``from_settings`` builds: the store owns (constructs) its client."""
    return OpenSearchStore(
        base_url=_BASE, index=_INDEX, dimensions=_DIMS, embedding_fingerprint=fingerprint
    )


async def test_steady_state_verification_is_read_only(engine: _Engine) -> None:
    store = _owned_store()
    await store.ensure_index()
    await store.aclose()

    assert engine.requests == [
        ("HEAD", f"/{_INDEX}"),
        ("GET", f"/{_INDEX}/_mapping"),
        ("GET", f"/_search/pipeline/{_PIPELINE}"),
    ]
    assert engine.writes() == []


async def test_later_stores_in_the_process_issue_no_schema_requests(engine: _Engine) -> None:
    first = _owned_store()
    await first.ensure_index()
    await first.aclose()
    verified = len(engine.requests)

    for _ in range(5):  # e.g. five documents of one connector sync
        store = _owned_store()
        await store.ensure_index()
        await store.aclose()

    assert len(engine.requests) == verified


async def test_the_record_expires_and_then_reverifies_read_only(
    engine: _Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    monkeypatch.setattr(store_module, "_clock", lambda: now[0])
    first = _owned_store()
    await first.ensure_index()
    await first.aclose()
    engine.requests.clear()

    now[0] += store_module._SCHEMA_VERIFIED_TTL_SECONDS + 1
    second = _owned_store()
    await second.ensure_index()
    await second.aclose()

    assert [method for method, _path in engine.requests] == ["HEAD", "GET", "GET"]


async def test_a_different_embedding_space_is_verified_and_still_fails_closed(
    engine: _Engine,
) -> None:
    first = _owned_store()
    await first.ensure_index()
    await first.aclose()

    other = _owned_store(fingerprint="a" * 64)
    with pytest.raises(DependencyError) as excinfo:
        await other.ensure_index()
    await other.aclose()
    assert excinfo.value.code == "embedding_space_mismatch"


async def test_drifted_mapping_and_pipeline_are_still_repaired(engine: _Engine) -> None:
    del engine.mapping["properties"]["acl_scope_ids"]
    engine.pipeline = None
    store = _owned_store()
    await store.ensure_index()
    await store.aclose()

    assert engine.writes() == [
        ("PUT", f"/{_INDEX}/_mapping"),
        ("PUT", f"/_search/pipeline/{_PIPELINE}"),
    ]
    assert "acl_scope_ids" in engine.mapping["properties"]
    assert engine.pipeline == store_module._pipeline_body()


async def test_a_failed_engine_request_forgets_the_record(engine: _Engine) -> None:
    first = _owned_store()
    await first.ensure_index()
    with pytest.raises(DependencyError):
        await first._request("POST", f"/{_INDEX}/_refresh")
    await first.aclose()
    engine.requests.clear()

    second = _owned_store()
    await second.ensure_index()
    await second.aclose()

    assert [method for method, _path in engine.requests] == ["HEAD", "GET", "GET"]


async def test_an_injected_client_keeps_per_instance_verification(engine: _Engine) -> None:
    """Caller-supplied clients may route anywhere, so they never share the record."""

    def injected() -> OpenSearchStore:
        return OpenSearchStore(
            base_url=_BASE,
            index=_INDEX,
            dimensions=_DIMS,
            embedding_fingerprint=_FINGERPRINT,
            # Patched by the fixture to route to the engine double.
            client=store_module.httpx.AsyncClient(base_url=_BASE),
        )

    for _ in range(2):
        store = injected()
        await store.ensure_index()
        await store.aclose()

    assert [method for method, _path in engine.requests].count("HEAD") == 2
