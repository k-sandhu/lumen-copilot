"""Cascade probes for ``outlook`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import UTC, datetime
from unittest import mock
from uuid import UUID, uuid4

import httpx

import app.net.egress as net_egress
from app.connectors.base import AclMappingContext, ConnectorRun, SyncPage
from app.connectors.oauth import build_authenticated_client
from app.connectors.outlook import CONNECTOR
from app.connectors.outlook.connector import _CASCADE_REFETCH_BUDGET
from app.domain.entities import Source, SourceStatus

from .subject import CascadeProbe

_ALICE_ID = UUID("11111111-1111-4111-8111-111111111111")
_DEFAULT_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": _ALICE_ID},
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "20.190.159.0"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


def _source() -> Source:
    now = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)
    return Source(
        id=uuid4(),
        tenant_id=uuid4(),
        owner_id=_ALICE_ID,
        type="outlook",
        config={"include_mail": True, "include_calendar": False, "folder_ids": ["inbox"]},
        status=SourceStatus.READY,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


async def _drain(pages: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in pages]


async def _replay(
    handler: httpx.MockTransport, *, mail_deltas: dict[str, str]
) -> Sequence[SyncPage]:
    cursor = json.dumps(
        {
            "v": 1,
            "mailbox": "alice@acme.test",
            "mail_deltas": mail_deltas,
            "calendar_deltas": {},
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    with _guard_stubbed():
        client = build_authenticated_client(
            CONNECTOR.oauth_spec(),
            access_token="outlook-probe-token",
            timeout=5.0,
            inner_transport=handler,
        )
        try:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source(),
                    cursor,
                    ConnectorRun(http=client, acl_context=_DEFAULT_CTX),
                )
            )
        finally:
            await client.aclose()


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """A second folder delta replay faults after the first folder commits → INCOMPLETE."""

    def _handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1.0/me":
            return httpx.Response(200, json={"mail": "alice@acme.test"})
        if path == "/v1.0/me/mailFolders/f-a-ok/messages/delta":
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "m-ok",
                            "conversationId": "c-ok",
                            "subject": "OK",
                            "bodyPreview": "hello",
                            "parentFolderId": "f-a-ok",
                        }
                    ],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/f-a-ok/messages/delta?$deltatoken=ok-2",
                },
            )
        if path == "/v1.0/me/mailFolders/f-b-fail/messages/delta":
            return httpx.Response(500, json={"error": {"code": "InternalServerError"}})
        return httpx.Response(404)

    return await _replay(
        httpx.MockTransport(_handle),
        mail_deltas={
            "f-a-ok": "https://graph.microsoft.com/v1.0/me/mailFolders/f-a-ok/messages/delta?$deltatoken=ok-1",
            "f-b-fail": "https://graph.microsoft.com/v1.0/me/mailFolders/f-b-fail/messages/delta?$deltatoken=fail-1",
        },
    )


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """More changed messages in one delta replay than the refetch budget allows."""
    items = [
        {
            "id": f"m-{idx}",
            "conversationId": f"c-{idx}",
            "subject": f"Message {idx}",
            "bodyPreview": "body",
            "parentFolderId": "inbox",
        }
        for idx in range(_CASCADE_REFETCH_BUDGET + 1)
    ]

    def _handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.0/me":
            return httpx.Response(200, json={"mail": "alice@acme.test"})
        if request.url.path == "/v1.0/me/mailFolders/inbox/messages/delta":
            return httpx.Response(
                200,
                json={
                    "value": items,
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=d2",
                },
            )
        return httpx.Response(404)

    return await _replay(
        httpx.MockTransport(_handle),
        mail_deltas={
            "inbox": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=d1"
        },
    )


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, readable delta replay with a deleted item stays COMPLETE."""

    def _handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.0/me":
            return httpx.Response(200, json={"mail": "alice@acme.test"})
        if request.url.path == "/v1.0/me/mailFolders/inbox/messages/delta":
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"id": "m-gone", "@removed": {"reason": "deleted"}},
                        {
                            "id": "m-live",
                            "conversationId": "c-live",
                            "subject": "Live",
                            "bodyPreview": "updated",
                            "parentFolderId": "inbox",
                        },
                    ],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=d2",
                },
            )
        return httpx.Response(404)

    return await _replay(
        httpx.MockTransport(_handle),
        mail_deltas={
            "inbox": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=d1"
        },
    )


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="mid-replay Graph folder delta failure fails closed with INCOMPLETE",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="Graph delta feed exceeds per-run re-examination budget",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, readable delta replay stays COMPLETE",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
