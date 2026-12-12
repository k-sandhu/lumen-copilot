"""Cascade probes for ``confluence`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.confluence import CONNECTOR
from app.connectors.confluence.connector import _CASCADE_REFETCH_BUDGET
from tests.test_confluence_connector import (
    DEFAULT_CTX,
    FakeConfluence,
    _drain,
    _guarded_client,
    _source,
)

from .subject import CascadeProbe


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "104.192.141.1"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


async def _replay(fake: FakeConfluence) -> Sequence[SyncPage]:
    cursor = '{"v":1,"spaces":{"ENG":"2026-07-18T10:00:00Z"}}'
    with _guard_stubbed():
        async with _guarded_client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source(space_keys=["ENG"]),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


def _setup_space(fake: FakeConfluence) -> None:
    fake.add_space(
        "ENG",
        permissions=[
            {
                "subject": {"type": "user", "email": "alice@acme.test"},
                "operation": {"key": "read", "targetType": "space"},
            }
        ],
    )


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Descendant listing of a changed parent page errors out."""
    fake = FakeConfluence()
    _setup_space(fake)
    parent = fake.add_page("ENG", "parent-1", title="Parent", xhtml="<p>parent</p>")
    fake.add_page(
        "ENG",
        "child-1",
        title="Child",
        xhtml="<p>child</p>",
        ancestors=[{"id": "parent-1", "title": "Parent"}],
    )
    fake.fail_descendants_for.add("parent-1")
    fake.cql_pages["2026-07-18 10:00"] = [parent]
    return await _replay(fake)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Changed parent page has more descendants than one run may re-examine."""
    fake = FakeConfluence()
    _setup_space(fake)
    parent = fake.add_page("ENG", "parent-1", title="Parent", xhtml="<p>parent</p>")
    for index in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_page(
            "ENG",
            f"child-{index}",
            title=f"Child {index}",
            xhtml="<p>child</p>",
            ancestors=[{"id": "parent-1", "title": "Parent"}],
        )
    fake.cql_pages["2026-07-18 10:00"] = [parent]
    return await _replay(fake)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable parent-page cascade stays COMPLETE."""
    fake = FakeConfluence()
    _setup_space(fake)
    parent = fake.add_page("ENG", "parent-1", title="Parent", xhtml="<p>parent</p>")
    fake.add_page(
        "ENG",
        "child-1",
        title="Child",
        xhtml="<p>child</p>",
        ancestors=[{"id": "parent-1", "title": "Parent"}],
    )
    fake.cql_pages["2026-07-18 10:00"] = [parent]
    return await _replay(fake)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="descendant page listing for a changed parent page errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="changed parent page has more descendants than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable parent-page cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
