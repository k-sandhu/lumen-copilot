"""Composite (session_id, created_at, id) index for paged chat history (#864).

Every paged history read filters ``messages`` on ``session_id`` and orders by
``(created_at, id)``: the newest-first send-path pages (#428), the keyset
``list_for_session_page`` / ``list_for_session_after`` reads, and
``search_for_session_before``. With only ``ix_messages_session_id`` (0002) the
planner fetches every row of the session from the heap and top-N sorts it on
each page, so database work is O(session) per page. ``(session_id, created_at,
id)`` hands the rows over already ordered: a forward scan serves the ASC reads,
a backward scan serves ``created_at DESC, id DESC``, and the keyset predicate
becomes an index range, so a page stops after ``LIMIT`` rows.

``ix_messages_session_id`` is dropped because the composite index's leading
column covers every lookup it served: ``count_messages``, the per-session
``GROUP BY`` counts, and the ``chat_sessions`` ``ON DELETE CASCADE`` lookup. It
is referenced by name nowhere else. Keeping both would only add write cost to
the hottest insert path. The new index is created **before** the old one is
dropped, so ``session_id`` is never unindexed. The downgrade recreates the old
index before dropping the new one.

The index is built with a plain ``CREATE INDEX`` inside the migration
transaction. ``CONCURRENTLY`` is not used, for the same reason as 0004: no
migration in this chain uses an autocommit block, and a failed concurrent build
leaves an INVALID index that needs manual cleanup. The plain build takes a SHARE
lock on ``messages``, which blocks new turns from being written while it runs. On
a large production table, pre-build the index by hand with
``CREATE INDEX CONCURRENTLY ix_messages_session_created_id ON messages
(session_id, created_at, id)`` before running this migration. This revision
then sees an index with that name, skips its own build, and only drops the
redundant index.

Revision ID: 0057_message_history_index
Revises: 0056_source_sync_lease
Create Date: 2026-12-10 00:00:01+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0057_message_history_index"
down_revision: str | None = "0056_source_sync_lease"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_HISTORY_INDEX = "ix_messages_session_created_id"
_OLD_INDEX = "ix_messages_session_id"


def upgrade() -> None:
    # IF NOT EXISTS lets an operator pre-build the index CONCURRENTLY (see the
    # module docstring) without this revision failing on the name.
    op.create_index(
        _HISTORY_INDEX,
        "messages",
        ["session_id", "created_at", "id"],
        if_not_exists=True,
    )
    op.drop_index(_OLD_INDEX, table_name="messages")


def downgrade() -> None:
    op.create_index(_OLD_INDEX, "messages", ["session_id"])
    op.drop_index(_HISTORY_INDEX, table_name="messages")
