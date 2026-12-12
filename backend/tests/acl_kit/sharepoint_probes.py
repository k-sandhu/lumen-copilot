"""Cascade probes for ``sharepoint`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.sharepoint import CONNECTOR
from app.connectors.sharepoint.connector import _CASCADE_REFETCH_BUDGET
from tests.test_sharepoint_connector import (
    DEFAULT_CTX,
    DRIVE_DOCS,
    SITE_1,
    FakeSharePoint,
    _drain,
    _guarded_client,
    _source,
)

from .subject import CascadeProbe

_FOLDER_ID = "folder-cascade"


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "20.190.159.0"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


def _folder_change_cursor(fake: FakeSharePoint) -> str:
    return json.dumps(
        {
            "v": 1,
            "sites": [SITE_1],
            "drive_ids": None,
            "folder_ids": None,
            "folder_paths": None,
            "drives": {
                f"{SITE_1}|{DRIVE_DOCS}": {
                    "delta_link": fake.delta_url(DRIVE_DOCS, "probe-tok"),
                    "root_id": "root-1",
                    "drive_perm_hash": None,
                }
            },
        },
        separators=(",", ":"),
        sort_keys=True,
    )


async def _replay(fake: FakeSharePoint) -> Sequence[SyncPage]:
    cursor = _folder_change_cursor(fake)
    with _guard_stubbed():
        async with _guarded_client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source(site_ids=[SITE_1]),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


def _setup_site_and_folder(fake: FakeSharePoint) -> None:
    fake.add_site(SITE_1)
    fake.add_drive(SITE_1, DRIVE_DOCS)
    fake.add_folder(
        DRIVE_DOCS,
        _FOLDER_ID,
        name="Engineering",
        parent_id="root-1",
        parent_path=f"/drives/{DRIVE_DOCS}/root:",
    )
    fake.delta_tokens["probe-tok"] = (
        [
            {
                "id": _FOLDER_ID,
                "name": "Engineering",
                "folder": {"childCount": 1},
                "parentReference": {"driveId": DRIVE_DOCS, "id": "root-1"},
            }
        ],
        None,
        "probe-tok-after",
    )


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Folder child listing fails during a folder permission-change cascade."""
    fake = FakeSharePoint()
    _setup_site_and_folder(fake)
    fake.add_file(
        DRIVE_DOCS,
        "doc-1",
        name="Spec.txt",
        content=b"spec",
        parent_id=_FOLDER_ID,
        parent_path=f"/drives/{DRIVE_DOCS}/root:/Engineering",
        add_to_initial_delta=False,
    )
    fake.fail_children_for.add((DRIVE_DOCS, _FOLDER_ID))
    return await _replay(fake)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Changed folder has more files than one run's cascade budget may re-examine."""
    fake = FakeSharePoint()
    _setup_site_and_folder(fake)
    for index in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_file(
            DRIVE_DOCS,
            f"doc-{index}",
            name=f"doc-{index}.txt",
            content=f"body {index}".encode(),
            parent_id=_FOLDER_ID,
            parent_path=f"/drives/{DRIVE_DOCS}/root:/Engineering",
            add_to_initial_delta=False,
        )
    return await _replay(fake)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable folder permission cascade stays COMPLETE."""
    fake = FakeSharePoint()
    _setup_site_and_folder(fake)
    fake.add_file(
        DRIVE_DOCS,
        "doc-1",
        name="Spec.txt",
        content=b"spec",
        parent_id=_FOLDER_ID,
        parent_path=f"/drives/{DRIVE_DOCS}/root:/Engineering",
        add_to_initial_delta=False,
    )
    return await _replay(fake)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="folder children listing fails during a SharePoint permission-change cascade",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="changed SharePoint folder has more descendants than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable SharePoint folder cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
