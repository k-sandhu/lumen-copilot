"""Provider-free regression tests for failed latency fixture setup (#843)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from tests.eval import test_chat_latency_live as harness


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_at", ["schema_create", "schema_tables", "index", "embedding"])
async def test_seed_cleans_owned_fixtures_and_preserves_original_error(
    monkeypatch: pytest.MonkeyPatch, failure_at: str
) -> None:
    engine = MagicMock()
    engine.dispose = AsyncMock()
    conn = engine.begin.return_value.__aenter__.return_value
    conn.execute = AsyncMock()
    conn.run_sync = AsyncMock()
    monkeypatch.setattr(harness, "create_async_engine", lambda *_args: engine)
    monkeypatch.setattr(harness, "_attach_search_path", MagicMock())

    store = MagicMock()
    store.ensure_index = AsyncMock()
    store.aclose = AsyncMock()
    make_store = MagicMock(return_value=store)
    monkeypatch.setattr(harness, "OpenSearchStore", make_store)
    monkeypatch.setattr(harness, "LLMGateway", MagicMock())
    close_embeddings = AsyncMock()
    monkeypatch.setattr(harness, "aclose_embedding_clients", close_embeddings)
    monkeypatch.setattr(harness, "async_sessionmaker", MagicMock())
    tenant, user = MagicMock(create=AsyncMock()), MagicMock(create=AsyncMock())
    monkeypatch.setattr(harness, "TenantRepository", lambda *_args: tenant)
    monkeypatch.setattr(harness, "UserRepository", lambda *_args: user)
    monkeypatch.setattr(harness, "hash_password", lambda _password: "synthetic-hash")

    original = RuntimeError("synthetic seed failure")
    seed_corpus = AsyncMock(side_effect=original)
    monkeypatch.setattr(harness, "seed_corpus", seed_corpus)
    if failure_at == "schema_create":
        conn.execute.side_effect = [None, original]
    elif failure_at == "schema_tables":
        conn.run_sync.side_effect = original
    elif failure_at == "index":
        # Model a partial index setup and a secondary error closing a client.
        store.ensure_index.side_effect = original
        close_embeddings.side_effect = RuntimeError(
            "secondary error with https://example.test/?token=unsafe-test-value"
        )

    deleted: list[str] = []

    async def delete(request: httpx.Request) -> httpx.Response:
        deleted.append(request.url.path)
        # Even a failed index delete must allow the pipeline and schema cleanup.
        return httpx.Response(503 if failure_at == "index" and len(deleted) == 1 else 404)

    client = httpx.AsyncClient(base_url="http://search.test", transport=httpx.MockTransport(delete))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kwargs: client)

    with pytest.raises(RuntimeError) as caught:
        await harness._seed()

    assert caught.value is original
    store.aclose.assert_awaited_once()
    engine.dispose.assert_awaited()
    close_embeddings.assert_awaited_once()
    statements = [str(call.args[0]) for call in conn.execute.await_args_list]
    schema = next(sql.split('"')[1] for sql in statements if sql.startswith("CREATE SCHEMA"))
    if failure_at.startswith("schema_"):
        store.ensure_index.assert_not_awaited()
        assert deleted == []
    else:
        store.ensure_index.assert_awaited_once()
        index = make_store.call_args.kwargs["index"]
        assert deleted == [f"/{index}", f"/_search/pipeline/{index}-hybrid"]
    if failure_at == "schema_create":
        assert not any(sql.startswith("DROP SCHEMA") for sql in statements)
    else:
        assert statements[-1] == f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'
    if failure_at == "index":
        notes = caught.value.__notes__
        assert any("embedding clients" in note and "RuntimeError" in note for note in notes)
        assert all("unsafe-test-value" not in note for note in notes)
        assert any("503" in note for note in notes)


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit, asyncio.CancelledError])
async def test_interrupt_during_cleanup_is_noted_and_reraised(
    interrupt: type[BaseException],
) -> None:
    """An interrupt raised BY cleanup wins (#880); an ordinary error is only a note.

    Swallowing Ctrl-C / SystemExit / cancellation here let a failed seed keep
    running its remaining cleanups and then surface as an ordinary test failure,
    so the run carried on to the next test instead of stopping.
    """
    original = RuntimeError("synthetic seed failure")

    async def cleanup() -> None:
        raise interrupt()

    with pytest.raises(interrupt):
        await harness._attempt_seed_cleanup(original, "seed schema", cleanup)

    assert any("seed schema" in note and interrupt.__name__ in note for note in original.__notes__)


@pytest.mark.asyncio
async def test_ordinary_cleanup_error_stays_a_note_on_the_original() -> None:
    original = RuntimeError("synthetic seed failure")

    async def cleanup() -> None:
        raise OSError("cleanup failed")

    await harness._attempt_seed_cleanup(original, "seed schema", cleanup)

    assert original.__notes__ == ["Latency fixture cleanup failed for seed schema: OSError"]
