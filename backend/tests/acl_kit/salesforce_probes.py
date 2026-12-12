"""Cascade probes for ``salesforce`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.salesforce import CONNECTOR
from app.connectors.salesforce.connector import _CASCADE_REFETCH_BUDGET
from tests.test_salesforce_connector import (
    DEFAULT_CTX,
    FakeSalesforce,
    _drain,
    _guarded_client,
    _source,
)

from .subject import CascadeProbe


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "13.108.246.34"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


async def _replay(fake: FakeSalesforce) -> Sequence[SyncPage]:
    cursor = (
        '{"v":1,"objects":{"Account":"2026-07-18T10:00:00Z","Opportunity":"2026-07-18T10:00:00Z"}}'
    )
    with _guard_stubbed():
        async with _guarded_client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source(objects=["Account", "Opportunity"]),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


def _setup_account(fake: FakeSalesforce) -> str:
    acc_id = "001000000000001AAA"
    fake.add_user("005000000000001AAA", "alice@acme.test")
    fake.add_account(acc_id, name="Acme Corp", owner_id="005000000000001AAA")
    return acc_id


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Child Opportunity listing for a changed Account errors out."""
    fake = FakeSalesforce()
    acc_id = _setup_account(fake)
    fake.add_opportunity(
        "006000000000001AAA",
        name="Deal 1",
        account_id=acc_id,
        owner_id="005000000000001AAA",
    )
    fake.fail_children_for.add(acc_id)
    fake.changed_accounts["2026-07-18T10:00:00Z"] = [fake.accounts[acc_id]]
    return await _replay(fake)


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Changed Account has more child Opportunities than one run may re-examine."""
    fake = FakeSalesforce()
    acc_id = _setup_account(fake)
    for index in range(_CASCADE_REFETCH_BUDGET + 1):
        opp_id = f"006{index:012d}AAA"
        fake.add_opportunity(
            opp_id,
            name=f"Deal {index}",
            account_id=acc_id,
            owner_id="005000000000001AAA",
        )
    fake.changed_accounts["2026-07-18T10:00:00Z"] = [fake.accounts[acc_id]]
    return await _replay(fake)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable Account cascade stays COMPLETE."""
    fake = FakeSalesforce()
    acc_id = _setup_account(fake)
    fake.add_opportunity(
        "006000000000001AAA",
        name="Deal 1",
        account_id=acc_id,
        owner_id="005000000000001AAA",
    )
    fake.changed_accounts["2026-07-18T10:00:00Z"] = [fake.accounts[acc_id]]
    return await _replay(fake)


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="child record listing for a changed Account errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="changed Account has more child records than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable Account cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
