"""LLM gateway import warm-up at app startup (#845).

``import litellm`` costs seconds (15-20 s on an image without bytecode). The
gateway imports it lazily, so before #845 the first model call after a process
start paid that import ON the event loop, freezing every other request. The
lifespan now imports it once, in a worker thread, before the app serves traffic.
These tests pin: the import runs off the loop thread, during lifespan startup
(not in a handler), bounded by a timeout, and a failing/hung import never
crashes or wedges startup.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.llm import warmup
from app.llm.warmup import warm_llm_gateway
from app.main import lifespan
from app.services.stream_registry import StreamRegistry


async def test_warm_up_imports_off_the_event_loop_thread() -> None:
    loop_thread = threading.get_ident()
    seen: list[int] = []

    def importer() -> None:
        seen.append(threading.get_ident())

    assert await warm_llm_gateway(timeout_seconds=5, importer=importer) is True
    assert len(seen) == 1
    assert seen[0] != loop_thread


async def test_warm_up_default_importer_targets_litellm(monkeypatch: pytest.MonkeyPatch) -> None:
    # The real import is not timed here: it takes from seconds to minutes
    # depending on bytecode and host load, so a timing assertion would flake.
    imported: list[str] = []
    monkeypatch.setattr(warmup.importlib, "import_module", imported.append)

    assert await warm_llm_gateway(timeout_seconds=5) is True
    assert imported == ["litellm"]


async def test_failed_import_is_logged_and_never_raises() -> None:
    def importer() -> None:
        raise ImportError("broken wheel")

    assert await warm_llm_gateway(timeout_seconds=5, importer=importer) is False


async def test_hung_import_is_bounded_by_the_timeout() -> None:
    release = threading.Event()

    def importer() -> None:
        release.wait(10)

    started = time.monotonic()
    try:
        assert await warm_llm_gateway(timeout_seconds=0.2, importer=importer) is False
        assert time.monotonic() - started < 5
    finally:
        release.set()


async def test_zero_timeout_disables_the_warm_up() -> None:
    calls: list[None] = []

    assert await warm_llm_gateway(timeout_seconds=0, importer=lambda: calls.append(None)) is False
    assert calls == []


def test_warm_up_timeout_setting_defaults_and_rejects_negative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LLM_WARMUP_TIMEOUT_SECONDS", raising=False)  # conftest sets 0
    assert Settings(_env_file=None).llm_warmup_timeout_seconds == 60.0  # type: ignore[call-arg]
    assert (
        Settings(_env_file=None, LLM_WARMUP_TIMEOUT_SECONDS=0).llm_warmup_timeout_seconds  # type: ignore[call-arg]
        == 0
    )
    with pytest.raises(ValidationError):
        Settings(_env_file=None, LLM_WARMUP_TIMEOUT_SECONDS=-1)  # type: ignore[call-arg]


def _bare_app(*, warmup_timeout: float = 5.0) -> FastAPI:
    # The offline suite disables the warm-up by default (tests/conftest.py);
    # these tests opt back in explicitly.
    app = FastAPI()
    app.state.settings = get_settings().model_copy(
        update={"llm_warmup_timeout_seconds": warmup_timeout}
    )
    app.state.stream_registry = StreamRegistry()
    return app


async def test_lifespan_startup_warms_the_gateway_before_serving() -> None:
    app = _bare_app()
    warm = AsyncMock(return_value=True)
    with (
        patch("app.main.get_object_store") as get_store,
        patch("app.main.provision_embedding_contract", AsyncMock(return_value="fp")),
        patch("app.main.warm_llm_gateway", warm),
    ):
        get_store.return_value.ensure_bucket = AsyncMock(return_value=None)
        async with lifespan(app):
            # Awaited during startup, i.e. before the first request is served.
            warm.assert_awaited_once_with(timeout_seconds=5.0)


async def test_lifespan_warm_up_runs_before_the_embedding_preflight() -> None:
    # The embedding preflight calls the gateway (and so imports litellm); warming
    # first keeps that import off the loop too.
    app = _bare_app()
    order: list[str] = []

    async def warm(**_kwargs: object) -> bool:
        order.append("warm")
        return True

    async def provision(_settings: Settings) -> str:
        order.append("provision")
        return "fp"

    with (
        patch("app.main.get_object_store") as get_store,
        patch("app.main.provision_embedding_contract", provision),
        patch("app.main.warm_llm_gateway", warm),
    ):
        get_store.return_value.ensure_bucket = AsyncMock(return_value=None)
        async with lifespan(app):
            assert order == ["warm", "provision"]


async def test_lifespan_survives_a_failing_warm_up(monkeypatch: pytest.MonkeyPatch) -> None:
    # Negative: a broken litellm install must not stop the API from booting.
    def broken() -> None:
        raise RuntimeError("litellm import exploded")

    monkeypatch.setattr(warmup, "_import_litellm", broken)
    provision = AsyncMock(return_value="fp")
    app = _bare_app()
    with (
        patch("app.main.get_object_store") as get_store,
        patch("app.main.provision_embedding_contract", provision),
    ):
        get_store.return_value.ensure_bucket = AsyncMock(return_value=None)
        async with lifespan(app):
            await asyncio.sleep(0)
    # Startup carried on past the failed warm-up.
    provision.assert_awaited_once()


def test_backend_image_compiles_bytecode_and_pins_the_local_cost_map() -> None:
    dockerfile = (Path(__file__).parents[1] / "Dockerfile").read_text(encoding="utf-8")
    install = next(line for line in dockerfile.splitlines() if "uv pip install" in line)
    assert "--compile-bytecode" in install
    assert "LITELLM_LOCAL_MODEL_COST_MAP=True" in dockerfile
