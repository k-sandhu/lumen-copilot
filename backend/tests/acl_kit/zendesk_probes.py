"""Cascade probes for ``zendesk`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.zendesk import CONNECTOR
from app.connectors.zendesk.connector import _CASCADE_REFETCH_BUDGET
from tests.test_zendesk_connector import (
    DEFAULT_CTX,
    FakeZendesk,
    _drain,
    _guarded_client,
    _source,
)

from .subject import CascadeProbe


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "104.16.51.111"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


async def _replay(fake: FakeZendesk) -> Sequence[SyncPage]:
    cursor = json.dumps(
        {
            "v": 1,
            "subdomain": "acme",
            "tickets_cursor": "cursor-cascade",
            "tickets_start_time": 1_784_368_800,
            "articles_start_time": 1_784_368_800,
            "deleted_tickets_since": "2026-07-18T10:00:00Z",
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    with _guard_stubbed():
        async with _guarded_client(fake, subdomain="acme") as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source(subdomain="acme", include_help_center=False),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Group-ticket listing for a changed Zendesk agent group errors out."""
    fake = FakeZendesk()
    fake.add_user(10, email="alice@acme.test", role="agent")
    fake.add_ticket(101, subject="Group ticket", is_public=True, assignee_id=10, group_id=20)
    fake.fail_group_tickets.add(20)
    fake.ticket_cursor_pages["cursor-cascade"] = {
        "tickets": [],
        "changed_group_ids": [20],
        "after_cursor": "cursor-cascade-next",
        "end_of_stream": True,
    }
    return await _replay(fake)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Changed Zendesk agent group holds more tickets than one run may re-examine."""
    fake = FakeZendesk()
    fake.add_user(10, email="alice@acme.test", role="agent")
    for index in range(1, _CASCADE_REFETCH_BUDGET + 2):
        fake.add_ticket(
            index, subject=f"Ticket {index}", is_public=True, assignee_id=10, group_id=20
        )
    fake.ticket_cursor_pages["cursor-cascade"] = {
        "tickets": [],
        "changed_group_ids": [20],
        "after_cursor": "cursor-cascade-next",
        "end_of_stream": True,
    }
    return await _replay(fake)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable group cascade stays COMPLETE."""
    fake = FakeZendesk()
    fake.add_user(10, email="alice@acme.test", role="agent")
    fake.add_ticket(101, subject="Group ticket", is_public=True, assignee_id=10, group_id=20)
    fake.ticket_cursor_pages["cursor-cascade"] = {
        "tickets": [],
        "changed_group_ids": [20],
        "after_cursor": "cursor-cascade-next",
        "end_of_stream": True,
    }
    return await _replay(fake)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="group ticket enumeration for a changed Zendesk group errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="changed Zendesk group contains more tickets than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable Zendesk group cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
