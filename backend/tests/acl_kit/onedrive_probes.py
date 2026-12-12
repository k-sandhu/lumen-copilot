"""Cascade probes for ``onedrive`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.onedrive import CONNECTOR
from app.connectors.onedrive.connector import _CASCADE_REFETCH_BUDGET, _encode_cursor
from tests.test_onedrive_connector import (
    DEFAULT_CTX,
    DRIVE_ID,
    FakeOneDrive,
    _drain,
    _guarded_client,
    _source,
)

from .subject import CascadeProbe


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "20.190.159.0"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


def _cascade_setup(fake: FakeOneDrive) -> str:
    fake.add_folder("folder-eng", name="Engineering")
    fake.add_folder("folder-sub", name="Sub", parent_id="folder-eng")
    fake.set_delta_page(
        "probe-cur",
        items=[fake.items["folder-sub"]],
        delta_link=fake.delta_url("probe-next"),
    )
    return _encode_cursor(
        drive_id=DRIVE_ID,
        delta_link=fake.delta_url("probe-cur"),
        selected_folder_ids=("folder-eng",),
    )


async def _replay(fake: FakeOneDrive, cursor: str) -> Sequence[SyncPage]:
    with _guard_stubbed():
        async with _guarded_client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source(mode="selected", drive_id=DRIVE_ID, folder_ids=["folder-eng"]),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Descendant listing of changed subfolder errors out during cascade."""
    fake = FakeOneDrive()
    cursor = _cascade_setup(fake)
    fake.add_file("file-1", name="Doc.md", parent_id="folder-sub", content=b"hello")
    fake.fail_children_of.add("folder-sub")
    return await _replay(fake, cursor)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Changed subfolder has more descendants than one run's cascade budget."""
    fake = FakeOneDrive()
    cursor = _cascade_setup(fake)
    for index in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_file(
            f"bulk-{index}",
            name=f"Bulk-{index}.md",
            parent_id="folder-sub",
            content=b"body",
        )
    return await _replay(fake, cursor)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable folder cascade stays COMPLETE."""
    fake = FakeOneDrive()
    cursor = _cascade_setup(fake)
    fake.add_file("file-1", name="Doc.md", parent_id="folder-sub", content=b"hello")
    return await _replay(fake, cursor)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="descendant listing of a changed OneDrive folder errors out mid-cascade",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="changed OneDrive folder has more descendants than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable OneDrive folder cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
