"""Cascade probes for ``slack`` — induce each ADR-0019 §3 cause in the REAL connector.

Drives ``CONNECTOR.fetch_changes`` (through the production guarded client)
against ``FakeSlack`` under each genuine failure condition and returns the
emitted pages so ``acl_kit`` verifies cause → ``PageIntegrity.INCOMPLETE``
(and the ``healthy_cascade`` control → ``PageIntegrity.COMPLETE``).
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.slack import CONNECTOR
from app.connectors.slack.connector import _CASCADE_REFETCH_BUDGET
from tests.test_slack_connector import (
    FakeSlack,
    _client,
    _ctx,
    _drain,
    _slack_source,
)

from .subject import CascadeProbe

_STALE_CURSOR = (
    'slack-v1:{"channels":{"G02SECRET":{"acl_hash":"stale-acl-hash","oldest":"1700000000.000100"}}}'
)


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "54.192.0.1"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


async def _replay(fake: FakeSlack) -> Sequence[SyncPage]:
    source = _slack_source({"mode": "selected_channels", "channel_ids": ["G02SECRET"]})
    with _guard_stubbed():
        async with _client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    source, _STALE_CURSOR, ConnectorRun(http=http, acl_context=_ctx())
                )
            )


def _base_fake() -> FakeSlack:
    fake = FakeSlack()
    fake.add_user("U01ALICE", display_name="Alice", email="alice@acme.test")
    fake.add_channel("G02SECRET", name="exec-private", is_private=True, members=["U01ALICE"])
    return fake


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Channel history listing fails mid-cascade after a membership change."""
    fake = _base_fake()
    fake.add_message("G02SECRET", ts="1700000100.000100", user="U01ALICE", text="Secret")
    fake.fail_history_of.add("G02SECRET")
    return await _replay(fake)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Changed private channel holds more messages than one cascade run may re-examine."""
    fake = _base_fake()
    for index in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_message(
            "G02SECRET",
            ts=f"170000{index:04d}.000100",
            user="U01ALICE",
            text=f"Message {index}",
        )
    return await _replay(fake)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable channel ACL cascade stays COMPLETE."""
    fake = _base_fake()
    fake.add_message("G02SECRET", ts="1700000100.000100", user="U01ALICE", text="Secret")
    return await _replay(fake)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="re-enumerating channel history after a membership change errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="the changed channel has more messages than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable channel cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
