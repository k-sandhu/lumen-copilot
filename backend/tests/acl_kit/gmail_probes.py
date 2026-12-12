"""Cascade probes for ``gmail`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.gmail import CONNECTOR
from app.connectors.gmail.connector import _CASCADE_REFETCH_BUDGET
from tests.test_gmail_connector import (
    DEFAULT_CTX,
    FakeGmail,
    _drain,
    _guarded_client,
    _source,
    make_message,
)

from .subject import CascadeProbe


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "142.250.4.95"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


async def _replay(fake: FakeGmail) -> Sequence[SyncPage]:
    cursor = json.dumps({"v": 1, "history_id": "100", "mailbox": "alice@acme.test"})
    with _guard_stubbed():
        async with _guarded_client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source({"label_ids": ["INBOX"]}),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Fetching a changed thread referenced by ``history.list`` errors out."""
    fake = FakeGmail(email="alice@acme.test", history_id="200")
    fake.fail_threads.add("t-fail")
    fake.history_pages[("100", None)] = {
        "history": [
            {
                "id": "101",
                "labelsAdded": [
                    {"message": {"id": "m-1", "threadId": "t-fail"}, "labelIds": ["INBOX"]}
                ],
            }
        ],
        "historyId": "200",
    }
    return await _replay(fake)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """More changed threads in one ``history.list`` replay than the refetch budget allows."""
    fake = FakeGmail(email="alice@acme.test", history_id="200")
    items = []
    for index in range(_CASCADE_REFETCH_BUDGET + 1):
        tid = f"t-{index}"
        mid = f"m-{index}"
        fake.add_thread(tid, [make_message(mid, thread_id=tid, label_ids=["INBOX"])])
        items.append({"message": {"id": mid, "threadId": tid}, "labelIds": ["INBOX"]})
    fake.history_pages[("100", None)] = {
        "history": [{"id": "101", "labelsAdded": items}],
        "historyId": "200",
    }
    return await _replay(fake)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully readable label-change replay stays COMPLETE."""
    fake = FakeGmail(email="alice@acme.test", history_id="200")
    fake.add_thread("t-ok", [make_message("m-ok", thread_id="t-ok", label_ids=["INBOX"])])
    fake.history_pages[("100", None)] = {
        "history": [
            {
                "id": "101",
                "labelsAdded": [
                    {"message": {"id": "m-ok", "threadId": "t-ok"}, "labelIds": ["INBOX"]}
                ],
            }
        ],
        "historyId": "200",
    }
    return await _replay(fake)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="re-fetching a changed Gmail thread from history.list errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="history.list references more changed threads than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully readable history replay stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
