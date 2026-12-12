"""Cascade probes for ``gcal`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.gcal import CONNECTOR
from app.connectors.gcal.connector import _CASCADE_REFETCH_BUDGET
from tests.test_gcal_connector import (
    DEFAULT_CTX,
    FakeGcal,
    _drain,
    _guarded_client,
    _source,
)

from .subject import CascadeProbe


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "142.250.4.95"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


async def _replay(fake: FakeGcal) -> Sequence[SyncPage]:
    # Stored acl_hash deliberately differs from the live calendar ACL so every
    # probe exercises the calendar-ACL-change cascade path.
    cursor = json.dumps(
        {
            "v": 1,
            "calendars": {
                "primary": {"sync_token": "tok-cascade", "acl_hash": "prior-acl-fingerprint"}
            },
        }
    )
    with _guard_stubbed():
        async with _guarded_client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source(calendar_ids=["primary"]),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Re-enumerating events after a calendar ACL change errors out."""
    fake = FakeGcal()
    fake.add_event("primary", "evt-1", summary="Board Review")
    fake.fail_full_events_for.add("primary")
    return await _replay(fake)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Changed calendar has more events than one run may re-examine."""
    fake = FakeGcal()
    for index in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_event("primary", f"evt-{index}", summary=f"Meeting {index}")
    return await _replay(fake)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable calendar-ACL cascade stays COMPLETE."""
    fake = FakeGcal()
    fake.add_event("primary", "evt-1", summary="Sprint Review")
    return await _replay(fake)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="re-enumerating events for a calendar after an ACL change errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="changed calendar has more events than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable calendar-ACL cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
