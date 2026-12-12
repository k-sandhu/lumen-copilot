"""Cascade probes for ``figma`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.figma import CONNECTOR
from app.connectors.figma.connector import (
    _CASCADE_REFETCH_BUDGET,
    _encode_cursor,
    _FileCursorEntry,
    _hash_permissions,
    _ProjectCursorEntry,
)
from tests.test_figma_connector import (
    DEFAULT_CTX,
    FakeFigma,
    _drain,
    _guarded_client,
    _source,
)

from .subject import CascadeProbe


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda _host: "104.18.32.7"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, _ip: url),
    ):
        yield


async def _replay(fake: FakeFigma, cursor: str) -> Sequence[SyncPage]:
    with _guard_stubbed():
        async with _guarded_client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source({"team_id": fake.team_id}),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Listing files of a project whose ACL changed errors out."""
    fake = FakeFigma(team_id="team-1")
    fake.add_project("proj-1", name="Design")
    fake.add_file("proj-1", "f-1", last_modified="2026-07-18T10:00:00Z", version="1")
    fake.fail_project_files.add("proj-1")
    cursor = _encode_cursor(
        team_id="team-1",
        since="2026-07-18T10:00:00Z",
        team_acl_hash=_hash_permissions(fake.team_permissions),
        projects={
            "proj-1": _ProjectCursorEntry(
                acl_hash="stale-project-acl-hash",
                files={"f-1": _FileCursorEntry(last_modified="2026-07-18T10:00:00Z", version="1")},
            )
        },
    )
    return await _replay(fake, cursor)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Changed project ACL has more descendant files than one run may re-examine."""
    fake = FakeFigma(team_id="team-1")
    fake.add_project("proj-1", name="Huge Design System")
    prev_files: dict[str, _FileCursorEntry] = {}
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fkey = f"f-{idx}"
        fake.add_file("proj-1", fkey, last_modified="2026-07-18T10:00:00Z", version="1")
        prev_files[fkey] = _FileCursorEntry(last_modified="2026-07-18T10:00:00Z", version="1")
    cursor = _encode_cursor(
        team_id="team-1",
        since="2026-07-18T10:00:00Z",
        team_acl_hash=_hash_permissions(fake.team_permissions),
        projects={
            "proj-1": _ProjectCursorEntry(acl_hash="stale-project-acl-hash", files=prev_files)
        },
    )
    return await _replay(fake, cursor)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable project ACL cascade stays COMPLETE."""
    fake = FakeFigma(team_id="team-1")
    fake.add_project("proj-1", name="Design")
    fake.add_file("proj-1", "f-1", last_modified="2026-07-18T10:00:00Z", version="1")
    cursor = _encode_cursor(
        team_id="team-1",
        since="2026-07-18T10:00:00Z",
        team_acl_hash=_hash_permissions(fake.team_permissions),
        projects={
            "proj-1": _ProjectCursorEntry(
                acl_hash="stale-project-acl-hash",
                files={"f-1": _FileCursorEntry(last_modified="2026-07-18T10:00:00Z", version="1")},
            )
        },
    )
    return await _replay(fake, cursor)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="project file enumeration for a changed project ACL errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="changed project ACL has more descendant files than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable project ACL cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
