"""Cascade probes for ``jira`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from unittest import mock

import httpx

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.jira import CONNECTOR
from app.connectors.jira.connector import _CASCADE_REFETCH_BUDGET
from app.connectors.oauth import build_authenticated_client
from tests.test_jira_connector import _CTX, FakeJira, _drain, _source

from .subject import CascadeProbe


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda _host: "104.192.141.1"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, _ip: url),
    ):
        yield


async def _bootstrap_and_replay(
    fake: FakeJira, *, mutate: mock.MagicMock | None = None
) -> Sequence[SyncPage]:
    source = _source(project_keys=["ENG"])
    with _guard_stubbed():
        http = build_authenticated_client(
            CONNECTOR.oauth_spec(),
            access_token="jira-probe-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            run = ConnectorRun(http=http, acl_context=_CTX)
            full = await CONNECTOR.sync(source, run)
            assert full.baseline_cursor is not None
            if mutate is not None:
                mutate()
            return await _drain(CONNECTOR.fetch_changes(source, full.baseline_cursor, run))
        finally:
            await http.aclose()


def _base_fake() -> FakeJira:
    fake = FakeJira()
    fake.add_project(
        "ENG",
        permissions=[
            {
                "permission": "BROWSE_PROJECTS",
                "holder": {"type": "user", "user": {"emailAddress": "alice@acme.test"}},
            },
            {
                "permission": "BROWSE_PROJECTS",
                "holder": {"type": "user", "user": {"emailAddress": "bob@acme.test"}},
            },
        ],
    )
    fake.add_issue("101", "ENG-1", "ENG", summary="Cascade Target")
    return fake


def _narrow_project_acl(fake: FakeJira) -> None:
    fake.permission_schemes["ENG"]["permissions"] = [
        {
            "permission": "BROWSE_PROJECTS",
            "holder": {"type": "user", "user": {"emailAddress": "alice@acme.test"}},
        }
    ]


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    fake = _base_fake()

    def _mutate() -> None:
        _narrow_project_acl(fake)
        fake.fail_search_projects.add("ENG")

    return await _bootstrap_and_replay(fake, mutate=mock.MagicMock(side_effect=_mutate))


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    fake = _base_fake()

    def _mutate() -> None:
        _narrow_project_acl(fake)
        for index in range(_CASCADE_REFETCH_BUDGET + 1):
            fake.add_issue(f"bulk-{index}", f"ENG-{index + 2}", "ENG", summary=f"Bulk {index}")

    return await _bootstrap_and_replay(fake, mutate=mock.MagicMock(side_effect=_mutate))


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    fake = _base_fake()

    def _mutate() -> None:
        _narrow_project_acl(fake)

    return await _bootstrap_and_replay(fake, mutate=mock.MagicMock(side_effect=_mutate))


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="re-enumerating a project's issues after a permission change fails",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="a changed project contains more issues than one run's cascade budget",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable project ACL change stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
