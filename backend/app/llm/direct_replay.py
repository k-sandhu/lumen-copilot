"""Ephemeral provider continuity data isolated to one answer, never persisted."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_state: ContextVar[dict[str, dict[str, Any]] | None] = ContextVar(
    "direct_answer_replay", default=None
)


@contextmanager
def direct_answer_scope() -> Iterator[None]:
    items: dict[str, dict[str, Any]] = {}
    token = _state.set(items)
    try:
        yield
    finally:
        for bag in items.values():
            bag.clear()
        items.clear()
        _state.reset(token)


def replay_items(model: str) -> dict[str, Any]:
    state = _state.get()
    return state.setdefault(model, {}) if state is not None else {}
