"""Cascade probes for ``hubspot`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from unittest import mock

import httpx

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.hubspot import CONNECTOR
from app.connectors.hubspot.connector import _CASCADE_REFETCH_BUDGET
from app.connectors.oauth import build_authenticated_client
from tests.test_hubspot_connector import _CTX, FakeHubSpot, _drain, _source

from .subject import CascadeProbe


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda _host: "104.16.250.5"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, _ip: url),
    ):
        yield


def _base_fake() -> FakeHubSpot:
    fake = FakeHubSpot()
    fake.add_user("u-alice", email="alice@acme.test", primary_team_id="team-sales")
    fake.add_user("u-bob", email="bob@acme.test", primary_team_id="team-sales")
    fake.add_team("team-sales", name="Sales", user_ids=["u-alice", "u-bob"])
    fake.add_owner("o-alice", email="alice@acme.test", user_id="u-alice", team_ids=["team-sales"])
    fake.add_crm_object(
        "companies",
        "101",
        properties={
            "name": "Cascade Target Co",
            "hubspot_owner_id": "o-alice",
            "hubspot_team_id": "team-sales",
            "hs_lastmodifieddate": "2026-07-20T10:00:00Z",
        },
    )
    return fake


def _narrow_sales_team(fake: FakeHubSpot) -> None:
    fake.users = [u for u in fake.users if u["id"] != "u-bob"]
    fake.teams[0]["userIds"] = ["u-alice"]


async def _bootstrap_and_replay(
    fake: FakeHubSpot, *, mutate: mock.MagicMock | None = None
) -> Sequence[SyncPage]:
    source = _source(object_types=["companies"])
    with _guard_stubbed():
        http = build_authenticated_client(
            CONNECTOR.oauth_spec(),
            access_token="hubspot-probe-token",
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


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    fake = _base_fake()

    def _mutate() -> None:
        _narrow_sales_team(fake)
        fake.fail_list_types.add("companies")

    return await _bootstrap_and_replay(fake, mutate=mock.MagicMock(side_effect=_mutate))


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    fake = _base_fake()

    def _mutate() -> None:
        _narrow_sales_team(fake)
        for index in range(_CASCADE_REFETCH_BUDGET + 1):
            fake.add_crm_object(
                "companies",
                f"bulk-{index}",
                properties={
                    "name": f"Bulk Company {index}",
                    "hubspot_team_id": "team-sales",
                    "hs_lastmodifieddate": "2026-07-20T09:00:00Z",
                },
            )

    return await _bootstrap_and_replay(fake, mutate=mock.MagicMock(side_effect=_mutate))


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    fake = _base_fake()

    def _mutate() -> None:
        _narrow_sales_team(fake)

    return await _bootstrap_and_replay(fake, mutate=mock.MagicMock(side_effect=_mutate))


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="re-enumerating CRM objects after a HubSpot team membership change fails",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="a changed HubSpot team owns more CRM objects than one run's cascade budget",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable HubSpot team ACL change stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
