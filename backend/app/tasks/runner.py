"""Bridge a Celery task's sync entrypoint to its async core (#140).

Celery's prefork worker invokes tasks **synchronously**, so each task drives its
``*_async`` core on a private event loop via :func:`asyncio.run`. The catch: the
process-wide async engine (:mod:`app.db.session`) binds its pooled connections to
whatever event loop is running when they are first opened. ``asyncio.run`` closes
its loop on return, so a connection pooled by one task run would, on the *next*
run, be touched from a different — now closed — loop. Under ``asyncpg`` that
raises ``RuntimeError: ... got Future ... attached to a different loop`` /
``Event loop is closed``. Worse, the failure path that should mark a document
``failed`` also writes to the DB, so it crashes too, stranding the document in
``processing`` forever (an AC-6 violation).

:func:`run_task` closes that gap with the smallest possible change: it runs the
coroutine on a fresh loop (as before) and then disposes the engine **inside that
same loop**, before the loop closes, so no pooled connection ever outlives the
loop that created it. The next task starts from a clean, lazily-rebuilt engine.

The gateway's OpenAI embedding transports follow the same rule (#780):
``aclose_embedding_clients`` retires only this task loop's owned clients before
it closes. This does not clear LiteLLM's process-global caches or close a client
belonging to another active loop. The object store's long-lived S3 clients
(#528) are retired the same way by ``aclose_object_store_clients``.

This is fix option 1 from #140 (dispose-per-run); the alternatives — a single
persistent worker loop, or ``NullPool`` — are heavier and recorded there.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import TypeVar

from app.db.session import dispose_engine
from app.llm import aclose_embedding_clients
from app.sandbox.accounting import aclose_sandbox_accounting_pools
from app.storage import aclose_object_store_clients

_T = TypeVar("_T")


def run_task(coro: Coroutine[object, object, _T]) -> _T:
    """Run ``coro`` on a private loop, then retire its provider/DB/Redis resources.

    The disposal runs in a ``finally`` *within* the loop, so the engine's pooled
    connections are closed by the loop that owns them — even when ``coro`` raises
    (a failing run must not leave a stale, loop-bound connection for the next task
    to trip over). Mirrors ``asyncio.run(coro)``'s shape and return value; callers
    pass the coroutine exactly as they did to ``asyncio.run``.
    """

    async def _runner() -> _T:
        try:
            return await coro
        finally:
            await aclose_sandbox_accounting_pools()
            # Provider transports are owned by this loop, just like DB/Redis.
            await aclose_embedding_clients()
            # The object store's long-lived S3 clients are loop-bound too (#528).
            await aclose_object_store_clients()
            await dispose_engine()
            # Same rule for the rate limiter's pooled Redis client (#527): a
            # headless tool run (MCP / web search) can open one on this loop, and
            # a client left behind would be orphaned when the loop closes — the
            # #140 shape, one resource over. Imported here, not at module scope:
            # ``app.tasks.rate_limit`` is inside the package whose ``__init__``
            # imports the task modules, so a top-level import is a cycle.
            from app.tasks.rate_limit import aclose_async_rate_limit_pools

            await aclose_async_rate_limit_pools()

    return asyncio.run(_runner())
