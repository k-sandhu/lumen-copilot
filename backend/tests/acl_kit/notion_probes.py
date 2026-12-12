"""Cascade probes for ``notion`` — induce each §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.notion import CONNECTOR
from app.connectors.notion.connector import _CASCADE_REFETCH_BUDGET, _format_cursor
from tests.test_notion_connector import _CTX, FakeNotion, _client, _drain, _source

from .subject import CascadeProbe

_SINCE = _format_cursor(datetime(2026, 7, 18, 10, 0, tzinfo=UTC))


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "104.18.22.100"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


async def _replay(fake: FakeNotion) -> Sequence[SyncPage]:
    with _guard_stubbed():
        async with _client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source({"mode": "workspace"}),
                    _SINCE,
                    ConnectorRun(http=http, acl_context=_CTX),
                )
            )


def _setup_cascade_db(fake: FakeNotion) -> None:
    db = fake.add_database("db-cascade", title="Projects", last_edited_time="2026-07-18T12:00:00Z")
    fake.search_pages[None] = {"object": "list", "results": [db], "has_more": False}


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Database item query fails mid-cascade ⇒ ``integrity=incomplete``."""
    fake = FakeNotion()
    _setup_cascade_db(fake)
    fake.add_page(
        "row-1",
        title="Row 1",
        parent={"type": "database_id", "database_id": "db-cascade"},
        last_edited_time="2026-07-18T09:00:00Z",
    )
    fake.fail_db_ids.add("db-cascade")
    return await _replay(fake)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Cascaded database has more items than one run's budget ⇒ ``integrity=incomplete``."""
    fake = FakeNotion()
    _setup_cascade_db(fake)
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_page(
            f"bulk-{idx}",
            title=f"Bulk {idx}",
            parent={"type": "database_id", "database_id": "db-cascade"},
            last_edited_time="2026-07-18T09:00:00Z",
        )
    return await _replay(fake)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, enumerable database cascade stays COMPLETE."""
    fake = FakeNotion()
    _setup_cascade_db(fake)
    fake.add_page(
        "row-1",
        title="Row 1",
        parent={"type": "database_id", "database_id": "db-cascade"},
        last_edited_time="2026-07-18T09:00:00Z",
        permissions=[{"type": "person", "role": "can_read", "email": "alice@acme.test"}],
    )
    return await _replay(fake)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="the database item query of a changed database container errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="the changed database has more items than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable database cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
