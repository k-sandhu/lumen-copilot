"""Cascade probes for ``msteams`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.msteams import CONNECTOR
from app.connectors.msteams.connector import _CASCADE_REFETCH_BUDGET
from tests.test_msteams_connector import (
    DEFAULT_CTX,
    FakeMsTeams,
    _drain,
    _guarded_client,
    _source,
    aad_member,
)

from .subject import CascadeProbe

_CHANNEL_ID = "19:general@thread.tacv2"


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "20.190.159.0"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


def _stale_membership_cursor(fake: FakeMsTeams) -> str:
    return json.dumps(
        {
            "v": 1,
            "teams": ["team-1"],
            "channels": {
                f"team-1:{_CHANNEL_ID}": {
                    "delta_link": fake.delta_url("team-1", _CHANNEL_ID, "probe-tok"),
                    "last_modified": "2026-07-18T10:00:00Z",
                    "membership_hash": "stale-membership-hash-before-change",
                }
            },
        },
        separators=(",", ":"),
        sort_keys=True,
    )


async def _replay(fake: FakeMsTeams) -> Sequence[SyncPage]:
    cursor = _stale_membership_cursor(fake)
    with _guard_stubbed():
        async with _guarded_client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source(team_ids=["team-1"], channel_ids=[_CHANNEL_ID]),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


def _setup_team_and_channel(fake: FakeMsTeams) -> None:
    fake.add_team("team-1", members=[aad_member("alice@acme.test", roles=["owner"])])
    fake.add_channel("team-1", _CHANNEL_ID, display_name="General", membership_type="standard")


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Channel message listing fails during a membership-change cascade."""
    fake = FakeMsTeams()
    _setup_team_and_channel(fake)
    fake.add_message("team-1", _CHANNEL_ID, "msg-1", body_html="<p>hello</p>")
    fake.fail_messages_for.add(("team-1", _CHANNEL_ID))
    return await _replay(fake)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Changed channel has more threads than one run's cascade budget may re-examine."""
    fake = FakeMsTeams()
    _setup_team_and_channel(fake)
    for index in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_message("team-1", _CHANNEL_ID, f"msg-{index}", body_html=f"<p>body {index}</p>")
    return await _replay(fake)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable membership-change cascade stays COMPLETE."""
    fake = FakeMsTeams()
    _setup_team_and_channel(fake)
    fake.add_message("team-1", _CHANNEL_ID, "msg-1", body_html="<p>hello</p>")
    return await _replay(fake)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="channel message listing fails during a membership-change cascade",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="changed channel has more threads than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable membership cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
