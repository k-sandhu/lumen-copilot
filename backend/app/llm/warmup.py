"""Warm the LiteLLM import at process startup, off the event loop (#845).

``import litellm`` is expensive (seconds; 15-20 s on an image without compiled
bytecode). The gateway imports it lazily so importing ``app.llm`` stays cheap
for tests and tooling, but a lazy import inside an ``async`` call path runs ON
the event loop: the first model call after a process start froze every other
request (login, ``/health``) for the whole import.

:func:`warm_llm_gateway` pays that cost once, at lifespan startup, in a worker
thread (``asyncio.to_thread``), so a later in-handler ``import litellm`` is a
``sys.modules`` hit. It is best-effort and bounded:

* A failing import is logged and swallowed. The API still boots; the gateway's
  own lazy import then surfaces the real error, mapped, on first use.
* A hung import stops being awaited after ``timeout_seconds`` and startup
  proceeds; the thread finishes the import in the background.
* ``timeout_seconds == 0`` disables the warm-up (lazy import only).

Confined to ``app/llm/`` because it is the only importer of LiteLLM (ADR-0004).
"""

from __future__ import annotations

import asyncio
import importlib
import time
from collections.abc import Callable

from app.core.logging import get_logger

log = get_logger(__name__)


def _import_litellm() -> None:
    """Import LiteLLM into ``sys.modules`` (runs in a worker thread)."""
    importlib.import_module("litellm")


async def warm_llm_gateway(
    *,
    timeout_seconds: float,
    importer: Callable[[], object] | None = None,
) -> bool:
    """Import LiteLLM in a worker thread; ``True`` only if it finished in time.

    Never raises (except cancellation): startup must not depend on the warm-up.
    ``importer`` is a test seam; production uses the module's LiteLLM import.
    """
    if timeout_seconds <= 0:
        log.info("startup.llm_warmup_disabled")
        return False
    load = importer if importer is not None else _import_litellm
    started = time.perf_counter()
    try:
        await asyncio.wait_for(asyncio.to_thread(load), timeout=timeout_seconds)
    except TimeoutError:
        log.warning("startup.llm_warmup_timeout", timeout_seconds=timeout_seconds)
        return False
    except Exception as exc:  # noqa: BLE001 — best-effort; first use surfaces the error
        log.warning("startup.llm_warmup_failed", error=type(exc).__name__)
        return False
    log.info("startup.llm_warmup_done", seconds=round(time.perf_counter() - started, 3))
    return True


__all__ = ["warm_llm_gateway"]
