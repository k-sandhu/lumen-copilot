"""Cascade probes for ``box`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.box import CONNECTOR
from app.connectors.box.connector import _CASCADE_REFETCH_BUDGET, _encode_cursor
from tests.test_box_connector import (
    DEFAULT_CTX,
    FakeBox,
    _drain,
    _guarded_client,
    _source,
)

from .subject import CascadeProbe


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "74.112.186.157"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


async def _replay(fake: FakeBox) -> Sequence[SyncPage]:
    cursor = _encode_cursor("probe-pos-1", ("100",))
    with _guard_stubbed():
        async with _guarded_client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source(folder_ids=["100"]),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


def _wire_collab_change_event(fake: FakeBox) -> None:
    fake.events_pages["probe-pos-1"] = {
        "chunk_size": 1,
        "next_stream_position": "probe-pos-2",
        "entries": [
            {
                "event_id": "probe-evt-1",
                "event_type": "COLLAB_REMOVE",
                "source": {
                    "type": "collaboration",
                    "id": "collab-probe",
                    "item": {"type": "folder", "id": "100"},
                },
            }
        ],
    }
    fake.events_pages["probe-pos-2"] = {
        "chunk_size": 0,
        "next_stream_position": "probe-pos-2",
        "entries": [],
    }


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Descendant folder listing for a re-permissioned Box folder errors out."""
    fake = FakeBox()
    fake.add_folder("100", name="Finance", parent_id="0")
    fake.add_file("1001", name="budget.txt", parent_id="100", content=b"budget")
    fake.fail_folder_items.add("100")
    _wire_collab_change_event(fake)
    return await _replay(fake)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Re-permissioned Box folder has more descendants than one run may re-examine."""
    fake = FakeBox()
    fake.add_folder("100", name="Archive", parent_id="0")
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_file(f"2{idx:04d}", name=f"doc-{idx}.txt", parent_id="100", content=b"item")
    _wire_collab_change_event(fake)
    return await _replay(fake)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable Box folder cascade stays COMPLETE."""
    fake = FakeBox()
    fake.add_folder("100", name="Finance", parent_id="0")
    fake.add_file("1001", name="budget.txt", parent_id="100", content=b"budget")
    _wire_collab_change_event(fake)
    return await _replay(fake)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="descendant folder listing for a re-permissioned Box folder errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="re-permissioned Box folder has more descendants than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable Box folder cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
