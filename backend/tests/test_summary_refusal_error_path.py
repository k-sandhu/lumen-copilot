"""The summariser's failed-dispatch refusal must never mask the provider error (#879).

When the provider call fails after dispatch, ``_summarize`` records a refusal
(spend row + ``session.summarized`` audit event) and commits before re-raising.
If that bookkeeping itself raised, the NEW error replaced the provider's: the
task logged ``summarize.failed`` with the wrong error type and, worse, a
cancellation/shutdown became an ordinary ``Exception`` that the Celery wrapper
swallows. Offline (SQLite) — the same seam ``test_billed_cost`` drives.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.llm.calls import mark_dispatched
from app.tasks import summarize
from tests.test_session_summary import _summary_settings
from tests.test_session_summary import ctx as _summary_ctx

summary_ctx = _summary_ctx


class _LogRecorder:
    """Records ``log.<method>(event, **kw)`` calls on the summarize module logger.

    Patched, not captured: structlog runs with ``cache_logger_on_first_use=True``,
    so once an earlier test has used the module logger and something then
    reconfigures structlog, ``capture_logs`` edits a processor chain the cached
    logger no longer reads — the event prints to stdout but the capture sees
    nothing (order-dependent under the full suite). Same pattern as
    ``tests/test_chat_runtime.py::_KpiLogRecorder``.
    """

    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    def __getattr__(self, method: str) -> Any:
        def _record(event: str, **kw: object) -> None:
            self.events.append({"event": event, "log_level": method, **kw})

        return _record


class _ProviderDown(RuntimeError):
    """Stands in for whatever the provider raised mid-request."""


def _gateway_raising(exc: BaseException) -> type:
    class Gateway:
        def __init__(self, settings: object) -> None:
            pass

        async def chat(self, *args: Any, **kwargs: Any) -> Any:
            mark_dispatched()
            raise exc

    return Gateway


def _patch(monkeypatch: pytest.MonkeyPatch, provider_error: BaseException, refusal: Any) -> None:
    monkeypatch.setattr(summarize, "LLMGateway", _gateway_raising(provider_error))
    monkeypatch.setattr(summarize, "get_settings", lambda: _summary_settings(keep=4, min_batch=4))
    monkeypatch.setattr(summarize, "_refuse_summary", refusal)


async def _refusal_write_fails(*_args: Any, **_kwargs: Any) -> None:
    raise RuntimeError("audit insert failed")


async def test_failing_refusal_write_does_not_mask_the_provider_error(
    summary_ctx: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = _ProviderDown("provider down")
    _patch(monkeypatch, original, _refusal_write_fails)
    recorder = _LogRecorder()
    monkeypatch.setattr(summarize, "log", recorder)

    with pytest.raises(_ProviderDown) as caught:
        await summarize._summarize(summary_ctx.tenant_id, summary_ctx.session_id)

    assert caught.value is original
    failed = [e for e in recorder.events if e["event"] == "summarize.refusal_record_failed"]
    assert failed == [
        {
            "event": "summarize.refusal_record_failed",
            "log_level": "warning",
            "session_id": str(summary_ctx.session_id),
            "error_type": "RuntimeError",
        }
    ]


async def test_failing_refusal_write_keeps_a_cancellation_a_cancellation(
    summary_ctx: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Celery wrapper catches ``Exception`` only: a masked cancel is a lost cancel."""
    _patch(monkeypatch, asyncio.CancelledError(), _refusal_write_fails)

    with pytest.raises(asyncio.CancelledError):
        await summarize._summarize(summary_ctx.tenant_id, summary_ctx.session_id)


async def test_an_interrupt_during_the_refusal_write_still_propagates(
    summary_ctx: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Containment is for ordinary failures only; cancelling the write wins."""

    async def cancelled_write(*_args: Any, **_kwargs: Any) -> None:
        raise asyncio.CancelledError

    _patch(monkeypatch, _ProviderDown("provider down"), cancelled_write)

    with pytest.raises(asyncio.CancelledError):
        await summarize._summarize(summary_ctx.tenant_id, summary_ctx.session_id)
