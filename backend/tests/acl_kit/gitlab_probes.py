"""Cascade probes for ``gitlab`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.gitlab import CONNECTOR
from app.connectors.gitlab.connector import _CASCADE_REFETCH_BUDGET
from tests.test_gitlab_connector import (
    DEFAULT_CTX,
    FakeGitLab,
    _drain,
    _guarded_client,
    _source,
)

from .subject import CascadeProbe


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "172.65.251.78"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


async def _replay(fake: FakeGitLab) -> Sequence[SyncPage]:
    # Cursor carries an older ACL fingerprint so fetch_changes detects a project
    # membership/visibility cascade and re-examines the project's items.
    cursor = (
        '{"v":1,"projects":{"acme/platform":{"updated_after":"2026-07-18T10:00:00Z",'
        '"acl_fingerprint":"old-acl-fingerprint","project_id":"101"}}}'
    )
    with _guard_stubbed():
        async with _guarded_client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source(projects=["acme/platform"]),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


def _setup_project(fake: FakeGitLab) -> None:
    fake.add_project(
        101,
        path_with_namespace="acme/platform",
        visibility="private",
        members=[
            {
                "id": 1,
                "username": "alice",
                "email": "alice@acme.test",
                "access_level": 30,
                "state": "active",
                "expires_at": None,
            }
        ],
    )


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Listing project issues during an ACL cascade errors out (HTTP 500)."""
    fake = FakeGitLab()
    _setup_project(fake)
    fake.fail_issues_for.add(101)
    return await _replay(fake)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Project has more items than one cascade re-examination run may re-fetch."""
    fake = FakeGitLab()
    _setup_project(fake)
    for index in range(1, _CASCADE_REFETCH_BUDGET + 2):
        fake.add_issue(
            101,
            iid=index,
            title=f"Issue {index}",
            description="Cascade re-exam item.",
        )
    return await _replay(fake)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable project ACL cascade stays COMPLETE."""
    fake = FakeGitLab()
    _setup_project(fake)
    fake.add_issue(101, iid=1, title="Healthy Cascade Issue", description="Within budget.")
    return await _replay(fake)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="project issue enumeration during an ACL cascade errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="project ACL cascade has more items than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable project ACL cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
