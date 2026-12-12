"""Cascade probes for ``dropbox`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from unittest import mock

import httpx

import app.net.egress as net_egress
from app.connectors.base import AclMappingContext, ConnectorRun, SyncPage
from app.connectors.dropbox import CONNECTOR
from app.connectors.dropbox.connector import _CASCADE_REFETCH_BUDGET, _encode_cursor
from app.connectors.oauth import build_authenticated_client
from tests.test_dropbox_connector import _ALICE_ID, FakeDropbox, _drain, _source

from .subject import CascadeProbe

_PROBE_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": _ALICE_ID},
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "162.125.1.18"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


def _stale_acl_cursor(sf_id: str, sf_path: str) -> str:
    """A valid cursor whose shared-folder hash differs from the live member list."""
    return _encode_cursor(
        dropbox_cursor="probe-cursor-0",
        shared_folder_hashes={sf_id: "stale-shared-folder-hash"},
        shared_folder_paths={sf_id: sf_path},
    )


async def _replay(fake: FakeDropbox, sf_id: str, sf_path: str) -> Sequence[SyncPage]:
    src = _source({"path": ""})
    with _guard_stubbed():
        http = build_authenticated_client(
            CONNECTOR.oauth_spec(),
            access_token="dropbox-probe-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            return await _drain(
                CONNECTOR.fetch_changes(
                    src,
                    _stale_acl_cursor(sf_id, sf_path),
                    ConnectorRun(http=http, acl_context=_PROBE_CTX),
                )
            )
        finally:
            await http.aclose()


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Shared-folder ACL changed, and re-enumerating descendants fails (500)."""
    fake = FakeDropbox()
    fake.add_shared_folder(
        "sf-probe",
        "/probe",
        users=[{"email": "alice@acme.test", "role": "editor"}],
    )
    fake.add_file("/probe/doc.md", b"hello", parent_shared_folder_id="sf-probe")
    fake.fail_list_folder_paths.add("/probe")
    return await _replay(fake, "sf-probe", "/probe")


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Shared-folder ACL changed, and it has more files than ``_CASCADE_REFETCH_BUDGET``."""
    fake = FakeDropbox()
    fake.add_shared_folder(
        "sf-bulk",
        "/bulk",
        users=[{"email": "alice@acme.test", "role": "editor"}],
    )
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_file(f"/bulk/doc-{idx}.md", b"x", parent_shared_folder_id="sf-bulk")
    return await _replay(fake, "sf-bulk", "/bulk")


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable shared-folder cascade stays COMPLETE."""
    fake = FakeDropbox()
    fake.add_shared_folder(
        "sf-probe",
        "/probe",
        users=[{"email": "alice@acme.test", "role": "editor"}],
    )
    fake.add_file("/probe/doc.md", b"hello", parent_shared_folder_id="sf-probe")
    return await _replay(fake, "sf-probe", "/probe")


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="list_folder enumeration of a shared folder whose ACL changed errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="shared folder whose ACL changed has more files than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable shared-folder cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
