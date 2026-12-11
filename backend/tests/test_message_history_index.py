"""Composite ``messages (session_id, created_at, id)`` history index (#864).

Paged chat-history reads (newest-first send-path paging from #428, plus
``list_for_session_page`` / ``list_for_session_after`` /
``search_for_session_before``) filter on ``session_id`` and order by
``(created_at, id)``. With only ``ix_messages_session_id`` every page reads all
of the session's rows and runs a top-N sort, so database work is O(session) per
page. The composite index lets the planner walk the session's rows already in
order (forward or backward) and stop after one page.

Three offline-safe layers:

* the 0057 migration renders the composite CREATE and the redundant single-column
  DROP, and its downgrade restores the old index exactly;
* the ORM model declares the same index set, so ``create_all`` (SQLite tests) and
  ``alembic upgrade head`` (Postgres) build the same shape;
* SQLite's planner, given the ``create_all`` schema, serves the keyset page from
  the composite index with no temp B-tree sort (the regression this fixes).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import Index, create_engine, text

from app.db.base import Base

import app.db.models  # noqa: F401  isort: skip

_BACKEND_ROOT = Path(__file__).resolve().parent.parent
_HISTORY_INDEX = "ix_messages_session_created_id"
_OLD_INDEX = "ix_messages_session_id"


def _alembic_config() -> Config:
    cfg = Config(str(_BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_BACKEND_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", "postgresql+asyncpg://u:p@localhost/db")
    return cfg


def test_offline_history_index_migration_round_trips(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """0057 adds the composite index, drops the redundant one; downgrade reverses both."""
    from alembic import command

    cfg = _alembic_config()
    command.upgrade(cfg, "0056_source_sync_lease:0057_message_history_index", sql=True)
    up = capsys.readouterr().out.lower()
    # IF NOT EXISTS: an operator may pre-build it CONCURRENTLY on a large table.
    assert (
        f"create index if not exists {_HISTORY_INDEX} on messages (session_id, created_at, id)"
        in up
    )
    assert f"drop index {_OLD_INDEX}" in up
    # The replacement exists before the old index goes, so no window where a
    # session_id lookup (or the chat_sessions ON DELETE CASCADE) is unindexed.
    assert up.index(f"exists {_HISTORY_INDEX}") < up.index(f"drop index {_OLD_INDEX}")

    command.downgrade(cfg, "0057_message_history_index:0056_source_sync_lease", sql=True)
    down = capsys.readouterr().out.lower()
    assert f"create index {_OLD_INDEX} on messages (session_id)" in down
    assert f"drop index {_HISTORY_INDEX}" in down
    assert down.index(f"create index {_OLD_INDEX}") < down.index(f"drop index {_HISTORY_INDEX}")


def test_message_model_declares_the_history_index() -> None:
    """create_all and the migrations agree: composite present, single-column gone."""
    indexes = {
        ix.name: [col.name for col in ix.columns]
        for ix in Base.metadata.tables["messages"].indexes
        if isinstance(ix, Index)
    }
    assert indexes.get(_HISTORY_INDEX) == ["session_id", "created_at", "id"]
    assert _OLD_INDEX not in indexes
    # The tenant_id index (TenantScopedMixin, 0002) is untouched.
    assert indexes.get("ix_messages_tenant_id") == ["tenant_id"]


def test_sqlite_newest_first_page_uses_history_index_without_sort() -> None:
    """The keyset page is served in index order: no per-page sort of the session."""
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with engine.connect() as conn:
            plan = " | ".join(
                str(row[-1])
                for row in conn.execute(
                    text(
                        "EXPLAIN QUERY PLAN "
                        "SELECT id FROM messages "
                        "WHERE session_id = :sid "
                        "AND (created_at < :ts OR (created_at = :ts AND id < :mid)) "
                        "ORDER BY created_at DESC, id DESC LIMIT 20"
                    ),
                    {"sid": "s", "ts": "2026-01-01", "mid": "m"},
                )
            )
    finally:
        engine.dispose()
    assert _HISTORY_INDEX in plan, plan
    assert "TEMP B-TREE" not in plan.upper(), plan
