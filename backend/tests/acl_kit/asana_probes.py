"""Cascade probes for ``asana`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.asana import CONNECTOR
from app.connectors.asana.connector import _CASCADE_REFETCH_BUDGET, _encode_cursor
from app.connectors.base import ConnectorRun, SyncPage
from tests.test_asana_connector import (
    DEFAULT_CTX,
    FakeAsana,
    _drain,
    _guarded_client,
    _source,
)

from .subject import CascadeProbe


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "52.22.14.1"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


def _stale_acl_cursor() -> str:
    return _encode_cursor(
        workspace_gid="ws-1",
        since="2026-07-18T10:00:00Z",
        projects={
            "proj-1": {
                "sync_token": "tok-probe",
                "acl_hash": "stale-acl-hash-for-cascade",
                "task_gids": ["task-0"],
            }
        },
    )


async def _replay(fake: FakeAsana) -> Sequence[SyncPage]:
    with _guard_stubbed():
        async with _guarded_client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source({"workspace_gid": "ws-1", "project_gids": ["proj-1"]}),
                    _stale_acl_cursor(),
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Project ACL changed, and task enumeration during cascade errors out (500)."""
    fake = FakeAsana()
    fake.add_project("proj-1", privacy_setting="private_to_members", public=False)
    fake.add_task("proj-1", "task-0")
    fake.fail_tasks_for.add("proj-1")
    return await _replay(fake)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Project ACL changed, and it has more tasks than ``_CASCADE_REFETCH_BUDGET``."""
    fake = FakeAsana()
    fake.add_project("proj-1", privacy_setting="private_to_members", public=False)
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_task("proj-1", f"task-{idx}", name=f"Task {idx}")
    return await _replay(fake)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable project ACL cascade stays COMPLETE."""
    fake = FakeAsana()
    fake.add_project("proj-1", privacy_setting="private_to_members", public=False)
    fake.add_task("proj-1", "task-0")
    return await _replay(fake)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="task enumeration of a project whose ACL changed errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="a project whose ACL changed has more tasks than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable project ACL cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
