"""Cascade probes for ``bitbucket`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from unittest import mock

import httpx

import app.net.egress as net_egress
from app.connectors.base import AclMappingContext, ConnectorRun, SyncPage
from app.connectors.bitbucket import CONNECTOR
from app.connectors.bitbucket.connector import _CASCADE_REFETCH_BUDGET, _encode_cursor
from app.connectors.oauth import build_authenticated_client
from tests.test_bitbucket_connector import _ALICE_ID, FakeBitbucket, _drain, _source

from .subject import CascadeProbe

_PROBE_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": _ALICE_ID},
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "104.192.141.1"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


def _stale_acl_cursor(full_name: str) -> str:
    """A valid cursor whose ``acl_hash`` differs from the live repo ACL."""
    return _encode_cursor(
        since="2026-07-20T00:00:00Z",
        repos={
            full_name: {
                "branch": "main",
                "hash": "hash-1",
                "acl_hash": "stale-acl-hash-for-cascade",
                "files": ["README.md"],
                "prs": [],
                "issues": [],
            }
        },
    )


async def _replay(fake: FakeBitbucket, full_name: str) -> Sequence[SyncPage]:
    src = _source({"repos": [full_name], "include_prs": False, "include_issues": False})
    with _guard_stubbed():
        http = build_authenticated_client(
            CONNECTOR.oauth_spec(),
            access_token="probe-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            return await _drain(
                CONNECTOR.fetch_changes(
                    src,
                    _stale_acl_cursor(full_name),
                    ConnectorRun(http=http, acl_context=_PROBE_CTX),
                )
            )
        finally:
            await http.aclose()


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Repo ACL changed, and the tree enumeration during cascade fails (500)."""
    fake = FakeBitbucket()
    fake.add_repo("acme/probe", is_private=True, commit_hash="hash-1")
    fake.user_permissions["acme/probe"] = [
        {"permission": "read", "user": {"account_id": "acc-alice", "email": "alice@acme.test"}}
    ]
    fake.add_file("acme/probe", "README.md", b"hello", commit_hash="hash-1")
    fake.fail_trees_for.add("acme/probe")
    return await _replay(fake, "acme/probe")


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Repo ACL changed, and it has more files than ``_CASCADE_REFETCH_BUDGET``."""
    fake = FakeBitbucket()
    fake.add_repo("acme/bulk", is_private=True, commit_hash="hash-1")
    fake.user_permissions["acme/bulk"] = [
        {"permission": "read", "user": {"account_id": "acc-alice", "email": "alice@acme.test"}}
    ]
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_file("acme/bulk", f"doc{idx}.md", b"x", commit_hash="hash-1")
    return await _replay(fake, "acme/bulk")


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable repo ACL cascade stays COMPLETE."""
    fake = FakeBitbucket()
    fake.add_repo("acme/probe", is_private=True, commit_hash="hash-1")
    fake.user_permissions["acme/probe"] = [
        {"permission": "read", "user": {"account_id": "acc-alice", "email": "alice@acme.test"}}
    ]
    fake.add_file("acme/probe", "README.md", b"hello", commit_hash="hash-1")
    return await _replay(fake, "acme/probe")


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="source tree enumeration of a repo whose ACL changed errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="the repo whose ACL changed has more items than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable repo ACL cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
