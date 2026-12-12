"""One offline harness per connector — the fixtures the conformance rules need.

A rule can only bite if it can *run* the connector, and a connector can only be
run against its source. So each connector contributes a harness: a source row, a
framework-shaped :class:`ConnectorRun` over an ``httpx.MockTransport`` (never a
socket), the invalid configs its ``validate_config`` must reject, and — per
declared capability — cursor scenarios and ACL fixtures.

**A registered connector without a harness fails the kit.** That is deliberate:
the SDK's promise is "drop in a package and the framework does the rest", so the
matching obligation is "prove it here". Adding a connector is therefore a
two-file change: ``app/connectors/<name>/`` and a harness below.

Everything here is offline and hermetic:

* the Drive double is a scriptable dict-backed fake behind the **real** guarded
  client (:func:`app.connectors.oauth.build_authenticated_client`), with the
  shared egress primitive stubbed to a public-range answer — the guard's order
  (https → pinned host → resolve/range → pin) runs for real, no DNS, no socket;
* the web double replaces the client the connector constructs for itself, using
  a public IP literal so nothing resolves either.

This is a *separate*, deliberately small double from the one in
``test_gdrive_connector.py``: that file proves Drive behaviour in depth, this one
only needs enough Drive to exercise the SDK contract, and keeping them apart
means neither suite's fixtures constrain the other.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

import app.net.egress as net_egress
from app.connectors.asana.connector import _encode_cursor as _encode_asana_cursor
from app.connectors.asana.connector import _hash_acl as _hash_asana_acl
from app.connectors.base import AclMappingContext, ConnectorRun
from app.connectors.bitbucket.connector import _encode_cursor as _encode_bitbucket_cursor
from app.connectors.bitbucket.connector import _hash_acl as _hash_bitbucket_acl
from app.connectors.dropbox.connector import _encode_cursor as _encode_dropbox_cursor
from app.connectors.figma.connector import (
    _encode_cursor as _encode_figma_cursor,
)
from app.connectors.figma.connector import (
    _FileCursorEntry as _FigmaFileCursorEntry,
)
from app.connectors.figma.connector import (
    _hash_permissions as _hash_figma_permissions,
)
from app.connectors.figma.connector import (
    _ProjectCursorEntry as _FigmaProjectCursorEntry,
)
from app.connectors.gdrive.connector import _MY_DRIVE_CURSOR_TAG
from app.connectors.github.connector import _encode_cursor as _encode_github_cursor
from app.connectors.github.connector import _hash_acl as _hash_github_acl
from app.connectors.hubspot.connector import (
    _owner_fingerprint as _hubspot_owner_fingerprint,
)
from app.connectors.hubspot.connector import (
    _team_fingerprint as _hubspot_team_fingerprint,
)
from app.connectors.intercom.connector import _acl_hash as _intercom_acl_hash
from app.connectors.intercom.connector import _encode_cursor as _encode_intercom_cursor
from app.connectors.jira.connector import _acl_fingerprint as _jira_acl_fingerprint
from app.connectors.onedrive.connector import _encode_cursor as _encode_onedrive_cursor
from app.connectors.slack.connector import _acl_hash as _slack_acl_hash
from app.domain.entities import Source, SourceStatus
from tests.conformance.kit import AclCase, check_valid_config_round_trip

__all__ = ["ConnectorHarness", "harness_for", "harness_names"]

_GDOC = "application/vnd.google-apps.document"
_FOLDER_MIME = "application/vnd.google-apps.folder"

# A routable public literal: the web connector's SSRF guard accepts it without
# a DNS lookup, so the offline harness never resolves anything.
_PUBLIC_IP = "93.184.216.34"


def _source(source_type: str, config: dict[str, object]) -> Source:
    now = datetime.now(UTC)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        type=source_type,
        config=config,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


@dataclass
class ConnectorHarness:
    """Everything the kit needs to exercise one connector offline.

    Capability fixtures are optional and are only consumed when the connector
    actually declares the matching capability, so a credential-less connector
    like ``web`` carries none of them.
    """

    name: str
    valid_config: dict[str, object]
    invalid_configs: tuple[dict[str, object], ...]
    # The exact stable `code` each fault path must report, every time. Declared
    # here rather than inferred so a churned code is a visible diff, not a
    # silently-accepted change (ADR-0009 §1: the code is the API's contract).
    sync_fault_code: str | None = None
    changes_fault_code: str | None = None
    # fetch_changes fixtures (ADR-0019 §3)
    start_cursor: str | None = None
    expired_cursor: str | None = None
    fault_cursor: str | None = None
    cascade_cursor: str | None = None
    cascade_scope_id: str | None = None
    incomplete_cursor: str | None = None
    # map_acl fixtures (ADR-0019 §2)
    acl_context: AclMappingContext | None = None
    acl_cases: tuple[AclCase, ...] = ()

    def source(self) -> Source:
        from app.connectors.registry import get_connector

        stored = check_valid_config_round_trip(
            get_connector(self.name),
            self.valid_config,
            connector_name=self.name,
        )
        return _source(self.name, stored)

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        """The framework-shaped per-run context (ADR-0019 §4)."""
        raise NotImplementedError  # pragma: no cover — overridden per connector
        yield  # pragma: no cover — makes the base an async generator for typing

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        """A run whose provider **fails** — for the typed-fault rules.

        Every connector must have one: the ADR's "typed ConnectorError mapping"
        is about the faults a real run hits, not only about a rejected config.
        """
        raise NotImplementedError  # pragma: no cover — overridden per connector
        yield  # pragma: no cover — makes the base an async generator for typing


# --- web ---------------------------------------------------------------------


class _WebHarness(ConnectorHarness):
    """The credential-less connector: no OAuth, no cursor, no ACL mirror.

    Its ``ConnectorRun.http`` is anonymous and deliberately never dialled — the
    web connector keeps its own SSRF-guarded fetch chokepoint (ADR-0019 §4: "the
    web connector simply ignores the auth capability of its run"), so the run's
    transport answers 500 to make an accidental use loud.
    """

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        def _page(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text=(
                    "<html><head><title>Conformance</title></head>"
                    "<body><p>hello from the harness</p></body></html>"
                ),
            )

        async with self._patched(monkeypatch, _page) as run:
            yield run

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        """The source URL answers 503 — the web connector's `fetch_failed` path."""

        def _boom(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                503, headers={"content-type": "text/html"}, text="<p>upstream is down</p>"
            )

        async with self._patched(monkeypatch, _boom) as run:
            yield run

    @asynccontextmanager
    async def _patched(
        self,
        monkeypatch: pytest.MonkeyPatch,
        handler: Callable[[httpx.Request], httpx.Response],
    ) -> AsyncIterator[ConnectorRun]:
        # Built BEFORE the class patch below, so the anonymous run client is a
        # real client with its own explicit transport.
        anonymous = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(500)))
        real_client = httpx.AsyncClient

        def _factory(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
            return real_client(transport=httpx.MockTransport(handler), follow_redirects=False)

        monkeypatch.setattr("app.connectors.web.connector.httpx.AsyncClient", _factory)
        try:
            yield ConnectorRun(http=anonymous)
        finally:
            await anonymous.aclose()


_WEB = _WebHarness(
    name="web",
    valid_config={"url": f"http://{_PUBLIC_IP}/page"},
    invalid_configs=(
        {},
        {"url": ""},
        {"url": 123},
        {"url": "ftp://example.com/x"},
        {"url": "http://127.0.0.1/x"},
        {"url": "http://169.254.169.254/latest/meta-data"},
    ),
    sync_fault_code="fetch_failed",
)


# --- gdrive ------------------------------------------------------------------


class _FakeDrive:
    """A minimal scriptable Drive REST v3 double (dict in, JSON out).

    Only the endpoints the SDK contract needs: the start token, an enumeration
    (parent-aware, so a cascade re-examination really walks a subtree),
    per-file permissions + export, change-log replays, and ``about.get``. An
    unknown change token answers an empty terminal page whose
    ``newStartPageToken`` derives from it — which is what makes the cursor
    round-trip assertion meaningful rather than scripted.

    ``fail_all`` turns every request into a 500 (the typed-fault scenario);
    ``fault_tokens`` fails only a specific ``changes.list`` token, so an
    ordinary replay fault can be told apart from a dead cursor.
    """

    def __init__(self) -> None:
        self.files: dict[str, dict[str, Any]] = {}
        self.permissions: dict[str, list[dict[str, Any]]] = {}
        self.exports: dict[str, bytes] = {}
        self.changes_pages: dict[str, dict[str, Any]] = {}
        self.expired_tokens: set[str] = set()
        self.fault_tokens: set[str] = set()
        self.fail_all = False
        self.start_token = "baseline-0"

    def add_doc(
        self,
        file_id: str,
        *,
        name: str,
        permissions: list[dict[str, Any]],
        body: bytes,
        parent: str = "root-folder",
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": file_id,
            "name": name,
            "mimeType": _GDOC,
            "modifiedTime": "2026-07-18T10:00:00Z",
            "parents": [parent],
            # The harness source is `my_drive`, which is the account's OWN
            # files (#475) — so the fixtures are owned by the connecting account.
            "ownedByMe": True,
        }
        self.files[file_id] = entry
        self.permissions[file_id] = permissions
        self.exports[file_id] = body
        return entry

    def add_folder(self, folder_id: str, *, parent: str | None = None) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": folder_id,
            "name": folder_id,
            "mimeType": _FOLDER_MIME,
            "parents": [parent] if parent else [],
            "ownedByMe": True,
        }
        self.files[folder_id] = entry
        self.permissions[folder_id] = []
        return entry

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"error": "drive is unwell"})
        path = request.url.path
        params = request.url.params
        if path.endswith("/changes/startPageToken"):
            return self._json({"startPageToken": self.start_token})
        if path.endswith("/drive/v3/changes"):
            token = params.get("pageToken", "")
            if token in self.expired_tokens:
                return httpx.Response(410, json={"error": "expired"})
            if token in self.fault_tokens:
                return httpx.Response(500, json={"error": "transient"})
            page = self.changes_pages.get(token)
            if page is None:
                page = {"changes": [], "newStartPageToken": f"{token}-next"}
            return self._json(page)
        if path.endswith("/drive/v3/about"):
            return self._json({"user": {"emailAddress": "admin@acme.test"}})
        if path.endswith("/drive/v3/files"):
            return self._json({"files": self._list(params.get("q", ""))})
        if path.endswith("/permissions"):
            file_id = path.split("/files/")[1].split("/")[0]
            return self._json({"permissions": self.permissions.get(file_id, [])})
        if path.endswith("/export"):
            file_id = path.split("/files/")[1].split("/")[0]
            return httpx.Response(200, content=self.exports.get(file_id, b""))
        if "/files/" in path:
            file_id = path.rsplit("/", 1)[1]
            entry = self.files.get(file_id)
            if entry is None:
                return httpx.Response(404, json={"error": "not found"})
            return self._json(dict(entry))
        return httpx.Response(404, json={"error": "unrouted"})  # pragma: no cover

    def _list(self, query: str) -> list[dict[str, Any]]:
        """Honour ``'<id>' in parents`` so a subtree walk really is a subtree.

        Without this every enumeration returns the whole corpus, and a cascade
        re-examination would "succeed" by accident regardless of the scope the
        connector asked for.
        """
        if " in parents" in query:
            parent = query.split("'")[1]
            return [
                dict(entry)
                for entry in self.files.values()
                if parent in (entry.get("parents") or [])
            ]
        entries = [dict(entry) for entry in self.files.values()]
        if "'me' in owners" in query:  # Drive's owner filter (my_drive, #475)
            entries = [entry for entry in entries if entry.get("ownedByMe") is True]
        return entries

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


def _build_fake_drive() -> _FakeDrive:
    fake = _FakeDrive()
    fake.add_folder("root-folder")
    fake.add_folder("cascade-folder", parent="root-folder")
    fake.add_doc(
        "doc-conformance",
        name="Conformance Doc",
        permissions=[
            {"type": "user", "role": "reader", "emailAddress": "alice@acme.test"},
            # Denied by the §2 effective-read rules (unexpanded group) — present
            # so a real sync exercises the fail-closed path too.
            {"type": "group", "role": "reader", "emailAddress": "team@acme.test"},
        ],
        body=b"conformance body",
    )
    # A document INSIDE the cascade folder, so the container change has a real
    # descendant to re-examine.
    fake.add_doc(
        "doc-nested",
        name="Nested Doc",
        permissions=[{"type": "user", "role": "reader", "emailAddress": "alice@acme.test"}],
        body=b"nested body",
        parent="cascade-folder",
    )

    # A plain replay: one upsert + one removal, integrity complete.
    fake.changes_pages["cursor-1"] = {
        "changes": [
            {
                "changeType": "file",
                "fileId": "doc-conformance",
                "file": dict(fake.files["doc-conformance"]),
            },
            {"changeType": "file", "fileId": "doc-removed", "removed": True},
        ],
        "newStartPageToken": "baseline-1",
    }
    # A CONTAINER permission change: Drive emits no per-descendant event, so the
    # connector must surface the folder id in stale_scope_ids and re-examine
    # what is under it (ADR-0019 §3 cascade).
    fake.changes_pages["cursor-cascade"] = {
        "changes": [
            {
                "changeType": "file",
                "fileId": "cascade-folder",
                "file": dict(fake.files["cascade-folder"]),
            }
        ],
        "newStartPageToken": "baseline-cascade",
    }
    # A live change with NO file metadata: the connector cannot prove what the
    # change did to the mirror, so the page must fail closed.
    fake.changes_pages["cursor-incomplete"] = {
        "changes": [{"changeType": "file", "fileId": "doc-mystery"}],
        "newStartPageToken": "baseline-incomplete",
    }
    fake.expired_tokens.add("cursor-expired")
    fake.fault_tokens.add("cursor-fault")
    return fake


_ALICE = uuid.uuid4()
_GDRIVE_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": _ALICE},
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)


class _GdriveHarness(ConnectorHarness):
    """The managed connector: OAuth + incremental cursor + ACL mirror.

    ``run.http`` is the **real** framework client
    (:func:`~app.connectors.oauth.build_authenticated_client`) wrapped around the
    fake, so the connector is exercised exactly as the sync task would build it —
    bearer held inside the transport, host pinned to ``oauth_spec().allowed_hosts``.
    """

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _build_fake_drive()) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        """Drive answers 500 to everything — the `drive_api_error` path."""
        fake = _build_fake_drive()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeDrive
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        # Public-range resolve + passthrough pin: the REAL guard runs, offline.
        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "142.250.4.95")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("gdrive").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_GDRIVE = _GdriveHarness(
    name="gdrive",
    valid_config={"mode": "my_drive"},
    invalid_configs=(
        {},
        {"mode": "everything"},
        {"mode": "my_drive", "folder_id": "abc"},
        {"mode": "folder"},
        {"mode": "shared_drive"},
        {"mode": "shared_drive", "drive_id": "d1", "folder_id": "f1"},
    ),
    sync_fault_code="drive_api_error",
    changes_fault_code="drive_api_error",
    # `my_drive` cursors carry the owned-scope tag (#475); an untagged one is
    # refused as pre-narrowing. The fake's page keys stay raw Drive tokens.
    start_cursor=f"{_MY_DRIVE_CURSOR_TAG}cursor-1",
    expired_cursor=f"{_MY_DRIVE_CURSOR_TAG}cursor-expired",
    fault_cursor=f"{_MY_DRIVE_CURSOR_TAG}cursor-fault",
    cascade_cursor=f"{_MY_DRIVE_CURSOR_TAG}cursor-cascade",
    cascade_scope_id="cascade-folder",
    incomplete_cursor=f"{_MY_DRIVE_CURSOR_TAG}cursor-incomplete",
    acl_context=_GDRIVE_CTX,
    acl_cases=(
        AclCase(
            label="attested reader maps to that user only",
            raw={
                "permissions": [
                    {"type": "user", "role": "reader", "emailAddress": "alice@acme.test"},
                    {"type": "user", "role": "reader", "emailAddress": "bob@acme.test"},
                ]
            },
            # The source allows both readers; only the attested one is mappable,
            # so the mirror is a strict subset (deliberate under-sharing, §2).
            source_allow=frozenset({f"user:{_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="link-public maps to the tenant principal",
            raw={"permissions": [{"type": "anyone", "role": "reader"}]},
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="domain share grants nobody in v1",
            raw={"permissions": [{"type": "domain", "role": "reader", "domain": "acme.test"}]},
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
        AclCase(
            label="unexpanded group grants nobody",
            raw={
                "permissions": [
                    {"type": "group", "role": "reader", "emailAddress": "team@acme.test"}
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="expiring share grants nobody (no acl_expires_at in v1)",
            raw={
                "permissions": [
                    {
                        "type": "user",
                        "role": "reader",
                        "emailAddress": "alice@acme.test",
                        "expirationTime": "2030-01-01T00:00:00Z",
                    }
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="metadata-only view grants no content access",
            raw={
                "permissions": [
                    {
                        "type": "user",
                        "role": "reader",
                        "emailAddress": "alice@acme.test",
                        "view": "metadata",
                    }
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
    ),
)


# --- confluence --------------------------------------------------------------


class _FakeConfluence:
    """Minimal scriptable Confluence Cloud REST double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.space_permissions: list[dict[str, Any]] = [
            {
                "subjects": {
                    "user": {"results": [{"email": "alice@acme.test"}]},
                    "group": {"results": [{"name": "confluence-users"}]},
                },
                "operation": {"operation": "read", "targetType": "space"},
                "anonymousAccess": False,
            }
        ]
        self.pages: dict[str, dict[str, Any]] = {
            "page-parent": {
                "id": "page-parent",
                "type": "page",
                "status": "current",
                "title": "Architecture",
                "ancestors": [],
                "version": {"when": "2026-07-18T10:05:00Z"},
                "body": {"storage": {"value": "<h2>Overview</h2><p>Confluence architecture.</p>"}},
                "_links": {"webui": "/spaces/ENG/pages/page-parent/Architecture"},
            },
            "page-child": {
                "id": "page-child",
                "type": "page",
                "status": "current",
                "title": "Restricted Child",
                "ancestors": [{"id": "page-parent", "title": "Architecture"}],
                "version": {"when": "2026-07-18T10:06:00Z"},
                "body": {"storage": {"value": "<p>Sensitive runbook.</p>"}},
                "_links": {"webui": "/spaces/ENG/pages/page-child/Restricted+Child"},
            },
        }
        self.restrictions: dict[str, dict[str, Any]] = {
            "page-parent": {
                "operation": "read",
                "restrictions": {"user": {"results": []}, "group": {"results": []}},
            },
            "page-child": {
                "operation": "read",
                "restrictions": {
                    "user": {"results": [{"email": "alice@acme.test"}]},
                    "group": {"results": []},
                },
            },
        }
        self.descendants: dict[str, list[dict[str, Any]]] = {
            "page-parent": [self.pages["page-child"]],
            "page-child": [],
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"error": "confluence unavailable"})
        path = request.url.path
        params = request.url.params
        if path == "/me":
            return self._json({"email": "admin@acme.test"})
        if path.endswith("/space/ENG"):
            return self._json(
                {
                    "key": "ENG",
                    "name": "Engineering",
                    "permissions": self.space_permissions,
                    "_links": {"base": "https://acme.atlassian.net/wiki"},
                }
            )
        if path.endswith("/space/ENG/content/page"):
            return self._json({"results": list(self.pages.values()), "_links": {}})
        if path.endswith("/content/search"):
            cql = params.get("cql", "")
            if "2020-01-01 00:00" in cql:
                return httpx.Response(410, json={"message": "cursor expired"})
            if "2021-01-01 00:00" in cql:
                return httpx.Response(500, json={"message": "transient failure"})
            if "2026-07-18 10:00" in cql:
                return self._json(
                    {
                        "results": [
                            dict(self.pages["page-child"]),
                            {
                                "id": "page-archived",
                                "type": "page",
                                "status": "archived",
                                "version": {"when": "2026-07-18T10:07:00Z"},
                            },
                        ],
                        "_links": {},
                    }
                )
            if "2026-07-18 11:00" in cql:
                return self._json({"results": [dict(self.pages["page-parent"])], "_links": {}})
            if "2026-07-18 12:00" in cql:
                return self._json(
                    {"results": [{"id": "page-mystery", "type": "page"}], "_links": {}}
                )
            return self._json({"results": [], "_links": {}})
        if path.endswith("/restriction/byOperation/read"):
            page_id = path.split("/content/")[1].split("/")[0]
            return self._json(
                self.restrictions.get(
                    page_id,
                    {
                        "operation": "read",
                        "restrictions": {"user": {"results": []}, "group": {"results": []}},
                    },
                )
            )
        if path.endswith("/descendant/page"):
            page_id = path.split("/content/")[1].split("/")[0]
            return self._json({"results": self.descendants.get(page_id, []), "_links": {}})
        if path.endswith("/child/attachment"):
            return self._json({"results": [], "_links": {}})
        if path.endswith("/child/comment"):
            return self._json({"results": [], "_links": {}})
        return httpx.Response(404, json={"error": "unrouted"})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


_CONFLUENCE_ALICE = uuid.uuid4()
_CONFLUENCE_BOB = uuid.uuid4()
_CONFLUENCE_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _CONFLUENCE_ALICE,
        "bob@acme.test": _CONFLUENCE_BOB,
    },
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)


class _ConfluenceHarness(ConnectorHarness):
    """Managed Confluence Cloud connector harness over the real guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeConfluence()) as http:
            yield ConnectorRun(http=http, acl_context=_CONFLUENCE_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeConfluence()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_CONFLUENCE_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeConfluence
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "104.192.141.1")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("confluence").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="confluence-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_CONFLUENCE = _ConfluenceHarness(
    name="confluence",
    valid_config={
        "cloud_id": "cloud-123",
        "space_keys": ["ENG"],
        "site_url": "https://acme.atlassian.net/wiki",
    },
    invalid_configs=(
        {},
        {"cloud_id": "", "space_keys": ["ENG"]},
        {"cloud_id": "../evil", "space_keys": ["ENG"]},
        {"cloud_id": "cloud-123", "space_keys": []},
        {"cloud_id": "cloud-123", "space_keys": ["ENG OR 1=1"]},
        {
            "cloud_id": "cloud-123",
            "space_keys": ["ENG"],
            "site_url": "http://acme.atlassian.net/wiki",
        },
        {
            "cloud_id": "cloud-123",
            "space_keys": ["ENG"],
            "include_attachments": "yes",
        },
    ),
    sync_fault_code="confluence_api_error",
    changes_fault_code="confluence_api_error",
    start_cursor='{"v":1,"spaces":{"ENG":"2026-07-18T10:00:00Z"}}',
    expired_cursor='{"v":1,"spaces":{"ENG":"2020-01-01T00:00:00Z"}}',
    fault_cursor='{"v":1,"spaces":{"ENG":"2021-01-01T00:00:00Z"}}',
    cascade_cursor='{"v":1,"spaces":{"ENG":"2026-07-18T11:00:00Z"}}',
    cascade_scope_id="page:page-parent",
    incomplete_cursor='{"v":1,"spaces":{"ENG":"2026-07-18T12:00:00Z"}}',
    acl_context=_CONFLUENCE_CTX,
    acl_cases=(
        AclCase(
            label="unrestricted page in space maps attested space readers",
            raw={
                "space_permissions": [
                    {
                        "subject": {"type": "user", "email": "alice@acme.test"},
                        "operation": {"key": "read", "targetType": "space"},
                    },
                    {
                        "subject": {"type": "user", "email": "unattested@acme.test"},
                        "operation": {"key": "read", "targetType": "space"},
                    },
                ],
                "read_restrictions": [],
            },
            source_allow=frozenset({f"user:{_CONFLUENCE_ALICE}", "user:<unattested>"}),
            expected=frozenset({f"user:{_CONFLUENCE_ALICE}"}),
        ),
        AclCase(
            label="anonymous public space without page restrictions maps to tenant",
            raw={
                "space_permissions": [
                    {
                        "subject": {"type": "anonymous"},
                        "operation": {"key": "read", "targetType": "space"},
                    }
                ],
                "read_restrictions": [],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="restricted child page intersects space grant and never leaks bob or tenant",
            raw={
                "space_permissions": [
                    {
                        "subject": {"type": "anonymous"},
                        "operation": {"key": "read", "targetType": "space"},
                    },
                    {
                        "subject": {"type": "user", "email": "bob@acme.test"},
                        "operation": {"key": "read", "targetType": "space"},
                    },
                ],
                "read_restrictions": [
                    {
                        "operation": "read",
                        "restrictions": {
                            "user": {"results": [{"email": "alice@acme.test"}]},
                            "group": {"results": []},
                        },
                    }
                ],
            },
            source_allow=frozenset({f"user:{_CONFLUENCE_ALICE}"}),
            expected=frozenset({f"user:{_CONFLUENCE_ALICE}"}),
        ),
        AclCase(
            label="group-only page restriction fails closed even with space read",
            raw={
                "space_permissions": [
                    {
                        "subject": {"type": "user", "email": "alice@acme.test"},
                        "operation": {"key": "read", "targetType": "space"},
                    }
                ],
                "read_restrictions": [
                    {
                        "operation": "read",
                        "restrictions": {
                            "user": {"results": []},
                            "group": {"results": [{"name": "exec-only"}]},
                        },
                    }
                ],
            },
            source_allow=frozenset({f"user:{_CONFLUENCE_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="domain-only space permission grants nobody in v1",
            raw={
                "space_permissions": [
                    {
                        "subject": {"type": "domain", "domain": "acme.test"},
                        "operation": {"key": "read", "targetType": "space"},
                    }
                ],
                "read_restrictions": [],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
    ),
)


# --- notion ------------------------------------------------------------------


_NOTION_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": _ALICE},
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)


class _FakeNotion:
    """Minimal scriptable Notion REST API v1 double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.pages: dict[str, dict[str, Any]] = {
            "page-conformance": {
                "object": "page",
                "id": "page-conformance",
                "last_edited_time": "2026-07-18T10:00:00Z",
                "archived": False,
                "in_trash": False,
                "parent": {"type": "workspace", "workspace": True},
                "url": "https://www.notion.so/pageconformance",
                "properties": {
                    "title": {
                        "type": "title",
                        "title": [{"type": "text", "plain_text": "Conformance Page"}],
                    }
                },
                "permissions": [
                    {"type": "person", "role": "can_read", "email": "alice@acme.test"},
                    {"type": "teamspace", "role": "can_read", "name": "Engineering"},
                ],
            },
            "row-nested": {
                "object": "page",
                "id": "row-nested",
                "last_edited_time": "2026-07-18T09:00:00Z",
                "archived": False,
                "in_trash": False,
                "parent": {"type": "database_id", "database_id": "cascade-db"},
                "url": "https://www.notion.so/rownested",
                "properties": {
                    "title": {
                        "type": "title",
                        "title": [{"type": "text", "plain_text": "Nested Row"}],
                    }
                },
                "permissions": [
                    {"type": "person", "role": "can_read", "email": "alice@acme.test"},
                ],
            },
        }
        self.databases: dict[str, dict[str, Any]] = {
            "cascade-db": {
                "object": "database",
                "id": "cascade-db",
                "last_edited_time": "2026-07-18T11:00:00Z",
                "archived": False,
                "in_trash": False,
                "parent": {"type": "workspace", "workspace": True},
                "title": [{"type": "text", "plain_text": "Cascade DB"}],
            }
        }
        self.blocks: dict[str, list[dict[str, Any]]] = {
            "page-conformance": [
                {
                    "id": "b1",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [{"type": "text", "plain_text": "conformance notion body"}]
                    },
                }
            ],
            "row-nested": [
                {
                    "id": "b2",
                    "type": "paragraph",
                    "paragraph": {"rich_text": [{"type": "text", "plain_text": "nested row body"}]},
                }
            ],
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"code": "internal_server_error"})
        path = request.url.path
        if path == "/v1/users/me":
            return self._json({"object": "user", "id": "bot-1", "name": "Notion Bot"})
        if path == "/v1/search" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8") or "{}")
            cursor = body.get("start_cursor")
            if cursor == "expired":
                return httpx.Response(410, json={"code": "cursor_expired"})
            if cursor == "fault":
                return httpx.Response(500, json={"code": "internal_server_error"})
            if cursor == "cascade":
                return self._json(
                    {"object": "list", "results": [self.databases["cascade-db"]], "has_more": False}
                )
            if cursor == "incomplete":
                return self._json(
                    {"object": "list", "results": [{"object": "page"}], "has_more": False}
                )
            archived_page = {
                "object": "page",
                "id": "page-archived",
                "last_edited_time": "2026-07-18T10:30:00Z",
                "archived": True,
                "in_trash": False,
                "parent": {"type": "workspace", "workspace": True},
                "properties": {},
            }
            return self._json(
                {
                    "object": "list",
                    "results": [archived_page, self.pages["page-conformance"]],
                    "has_more": False,
                }
            )
        if path == "/v1/databases/cascade-db/query" and request.method == "POST":
            return self._json(
                {"object": "list", "results": [self.pages["row-nested"]], "has_more": False}
            )
        if path.startswith("/v1/blocks/") and path.endswith("/children"):
            bid = path.split("/v1/blocks/", 1)[1].rsplit("/children", 1)[0]
            return self._json(
                {"object": "list", "results": self.blocks.get(bid, []), "has_more": False}
            )
        return httpx.Response(404, json={"code": "object_not_found"})

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


class _NotionHarness(ConnectorHarness):
    """Managed Notion connector conformance harness."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeNotion()) as http:
            yield ConnectorRun(http=http, acl_context=_NOTION_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeNotion()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_NOTION_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeNotion
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "104.18.22.100")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("notion").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="conformance-notion-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_NOTION = _NotionHarness(
    name="notion",
    valid_config={"mode": "workspace"},
    invalid_configs=(
        {},
        {"mode": "everything"},
        {"mode": "workspace", "root_page_id": "p1"},
        {"mode": "page"},
        {"mode": "database"},
        {"mode": "database", "database_id": "d1", "root_page_id": "p1"},
    ),
    sync_fault_code="notion_api_error",
    changes_fault_code="notion_api_error",
    start_cursor="notion-v1:2026-07-18T00:00:00+00:00",
    expired_cursor="notion-v1:2026-07-18T00:00:00+00:00@expired",
    fault_cursor="notion-v1:2026-07-18T00:00:00+00:00@fault",
    cascade_cursor="notion-v1:2026-07-18T00:00:00+00:00@cascade",
    cascade_scope_id="cascade-db",
    incomplete_cursor="notion-v1:2026-07-18T00:00:00+00:00@incomplete",
    acl_context=_NOTION_CTX,
    acl_cases=(
        AclCase(
            label="attested person maps to that user only",
            raw={
                "permissions": [
                    {"type": "person", "role": "can_read", "email": "alice@acme.test"},
                    {"type": "person", "role": "can_read", "email": "bob@acme.test"},
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="published page maps to tenant principal",
            raw={"permissions": [{"type": "public", "role": "can_read"}]},
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="workspace/domain share grants nobody in v1",
            raw={
                "permissions": [
                    {"type": "workspace", "role": "can_read"},
                    {"type": "domain", "role": "can_read", "domain": "acme.test"},
                ]
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
        AclCase(
            label="unexpanded teamspace grants nobody",
            raw={"permissions": [{"type": "teamspace", "role": "can_read", "name": "Eng"}]},
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="archived page denies even when previously shared",
            raw={
                "archived": True,
                "permissions": [{"type": "person", "role": "can_read", "email": "alice@acme.test"}],
            },
            source_allow=frozenset(),
            expected=frozenset(),
        ),
    ),
)


# --- jira --------------------------------------------------------------------

_JIRA_CLOUD_ID = "cloud-conformance-1"
_JIRA_FINGERPRINT = _jira_acl_fingerprint(
    (
        {
            "permission": "BROWSE_PROJECTS",
            "type": "user",
            "emailAddress": "alice@acme.test",
            "active": True,
        },
    ),
    {},
)


def _jira_cursor(*, updated_at: str, fingerprint: str, issue_ids: list[str]) -> str:
    return json.dumps(
        {
            "v": 1,
            "projects": {
                "ENG": {
                    "updated_at": updated_at,
                    "issue_ids": issue_ids,
                    "acl_fingerprint": fingerprint,
                }
            },
        },
        separators=(",", ":"),
        sort_keys=True,
    )


class _FakeJiraConformance:
    """Minimal offline Jira Cloud REST v3 double for the SDK conformance kit."""

    def __init__(self) -> None:
        self.fail_all = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"errorMessages": ["jira is unwell"]})
        path = request.url.path
        params = request.url.params
        if path == "/me":
            return self._json({"account_id": "acc-admin", "email": "admin@acme.test"})
        prefix = f"/ex/jira/{_JIRA_CLOUD_ID}/rest/api/3"
        if not path.startswith(prefix):
            return httpx.Response(404, json={"errorMessages": ["unknown cloud"]})
        rel = path[len(prefix) :]
        if rel == "/myself":
            return self._json({"accountId": "acc-admin", "emailAddress": "admin@acme.test"})
        if rel == "/project/search":
            return self._json(
                {
                    "values": [{"id": "10000", "key": "ENG", "name": "Engineering"}],
                    "isLast": True,
                    "startAt": 0,
                    "maxResults": 50,
                    "total": 1,
                }
            )
        if rel == "/project/ENG/permissionscheme":
            return self._json(
                {
                    "id": 100,
                    "permissions": [
                        {
                            "permission": "BROWSE_PROJECTS",
                            "holder": {
                                "type": "user",
                                "user": {"emailAddress": "alice@acme.test", "active": True},
                            },
                        }
                    ],
                }
            )
        if rel == "/project/ENG/issuesecuritylevelscheme":
            return httpx.Response(404, json={"errorMessages": ["no security scheme"]})
        if rel == "/search/jql":
            jql = params.get("jql", "")
            if 'updated >= "2026-01-01 00:00"' in jql:
                return httpx.Response(500, json={"errorMessages": ["transient fault"]})
            if 'updated >= "2026-02-02 00:00"' in jql:
                # Missing issue id ⇒ unprovable page ⇒ PageIntegrity.INCOMPLETE.
                return self._json({"issues": [{"key": "ENG-999", "fields": {}}], "isLast": True})
            issue = {
                "id": "101",
                "key": "ENG-1",
                "fields": {
                    "project": {"key": "ENG"},
                    "summary": "Conformance Ticket",
                    "description": "Ticket body for conformance.",
                    "status": {"name": "Open"},
                    "priority": {"name": "Medium"},
                    "issuetype": {"name": "Task"},
                    "updated": "2026-07-18T10:30:00Z",
                    "security": None,
                    "comment": {"total": 0, "comments": []},
                },
            }
            if params.get("fields") == "id":
                return self._json({"issues": [{"id": "101"}], "isLast": True})
            return self._json({"issues": [issue], "isLast": True})
        return httpx.Response(404, json={"errorMessages": ["unrouted"]})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


class _JiraHarness(ConnectorHarness):
    """Managed Jira Cloud harness behind the real guarded OAuth client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeJiraConformance()) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeJiraConformance()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeJiraConformance
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda _host: "104.192.141.1")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, _ip: url)
        spec = get_connector("jira").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="jira-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_JIRA = _JiraHarness(
    name="jira",
    valid_config={
        "cloud_id": _JIRA_CLOUD_ID,
        "site_url": "https://acme.atlassian.net",
        "project_keys": ["ENG"],
    },
    invalid_configs=(
        {},
        {"cloud_id": ""},
        {"cloud_id": "../bad"},
        {"cloud_id": _JIRA_CLOUD_ID, "site_url": "http://acme.atlassian.net"},
        {"cloud_id": _JIRA_CLOUD_ID, "project_keys": []},
        {"cloud_id": _JIRA_CLOUD_ID, "project_keys": ["123INVALID"]},
    ),
    sync_fault_code="jira_api_error",
    changes_fault_code="jira_api_error",
    start_cursor=_jira_cursor(
        updated_at="2026-07-18T10:00:00Z",
        fingerprint=_JIRA_FINGERPRINT,
        issue_ids=["101", "102"],
    ),
    expired_cursor="corrupt-jira-cursor",
    fault_cursor=_jira_cursor(
        updated_at="2026-01-01T00:00:00Z",
        fingerprint=_JIRA_FINGERPRINT,
        issue_ids=["101"],
    ),
    cascade_cursor=_jira_cursor(
        updated_at="2026-07-18T10:00:00Z",
        fingerprint="stale-fingerprint-cascade",
        issue_ids=["101"],
    ),
    cascade_scope_id="project:ENG",
    incomplete_cursor=_jira_cursor(
        updated_at="2026-02-02T00:00:00Z",
        fingerprint=_JIRA_FINGERPRINT,
        issue_ids=["101"],
    ),
    acl_context=_GDRIVE_CTX,
    acl_cases=(
        AclCase(
            label="attested browse user maps to that user only",
            raw={
                "grants": [
                    {
                        "permission": "BROWSE_PROJECTS",
                        "type": "user",
                        "emailAddress": "alice@acme.test",
                    },
                    {
                        "permission": "BROWSE_PROJECTS",
                        "type": "user",
                        "emailAddress": "bob@acme.test",
                    },
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="public project browse maps to tenant principal",
            raw={"grants": [{"permission": "BROWSE_PROJECTS", "type": "anyone"}]},
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="restricted issue security narrows public project to attested user",
            raw={
                "grants": [{"permission": "BROWSE_PROJECTS", "type": "anyone"}],
                "issue_security": {
                    "level_id": "10001",
                    "members": [{"type": "user", "emailAddress": "alice@acme.test"}],
                },
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="restricted issue security with group-only fails closed",
            raw={
                "grants": [
                    {
                        "permission": "BROWSE_PROJECTS",
                        "type": "user",
                        "emailAddress": "alice@acme.test",
                    }
                ],
                "issue_security": {
                    "level_id": "10002",
                    "members": [{"type": "group", "name": "secops"}],
                },
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="non-browse permission grants nobody",
            raw={
                "grants": [
                    {
                        "permission": "ADMINISTER_PROJECTS",
                        "type": "user",
                        "emailAddress": "alice@acme.test",
                    }
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
    ),
)


# --- github ------------------------------------------------------------------


class _FakeGitHubConformance:
    """Minimal scriptable GitHub REST v3 double for SDK conformance checks."""

    def __init__(self) -> None:
        self.fail_all = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"message": "github is unwell"})
        path = request.url.path
        if path == "/user":
            return httpx.Response(200, json={"login": "admin", "email": "admin@acme.test"})
        if path == "/repos/acme/app":
            return httpx.Response(
                200,
                json={
                    "full_name": "acme/app",
                    "name": "app",
                    "private": True,
                    "visibility": "private",
                    "default_branch": "main",
                    "owner": {"login": "acme", "type": "Organization"},
                },
            )
        if path == "/repos/acme/app/branches/main":
            return httpx.Response(
                200,
                json={
                    "name": "main",
                    "commit": {
                        "sha": "sha-2",
                        "commit": {
                            "tree": {"sha": "tree-2"},
                            "committer": {"date": "2026-07-20T10:00:00Z"},
                        },
                    },
                },
            )
        if path == "/repos/acme/app/collaborators":
            return httpx.Response(
                200,
                json=[
                    {
                        "login": "alice",
                        "email": "alice@acme.test",
                        "permissions": {"pull": True},
                    }
                ],
            )
        if path == "/repos/acme/app/teams":
            return httpx.Response(200, json=[])
        if path == "/repos/acme/app/git/trees/tree-2":
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {
                            "path": "README.md",
                            "mode": "100644",
                            "type": "blob",
                            "sha": "blob-readme",
                            "size": 16,
                        }
                    ],
                },
            )
        if path == "/repos/acme/app/git/blobs/blob-readme":
            return httpx.Response(
                200,
                content=b"# Conformance\n",
                headers={"Content-Type": "application/vnd.github.raw+json"},
            )
        if path == "/repos/acme/app/compare/sha-1...sha-2":
            return httpx.Response(
                200,
                json={
                    "status": "ahead",
                    "files": [
                        {"filename": "README.md", "status": "modified"},
                        {"filename": "old.md", "status": "removed"},
                    ],
                },
            )
        if path == "/repos/acme/app/compare/sha-expired...sha-2":
            return httpx.Response(404, json={"message": "Not Found"})
        if path == "/repos/acme/app/compare/sha-fault...sha-2":
            return httpx.Response(500, json={"message": "transient"})
        if path == "/repos/acme/app/compare/sha-incomplete...sha-2":
            return httpx.Response(200, json={"status": "ahead"})
        if path == "/repos/acme/app/issues":
            return httpx.Response(200, json=[])
        if path == "/repos/acme/app/pulls":
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": f"unrouted: {path}"})


_GITHUB_ACL_HASH = _hash_github_acl(
    {
        "private": True,
        "direct_only": False,
        "permissions": [
            {
                "email": "alice@acme.test",
                "inherited": False,
                "role": "pull",
                "type": "user",
            }
        ],
    }
)


def _github_cursor(*, sha: str, acl_hash: str = _GITHUB_ACL_HASH) -> str:
    return _encode_github_cursor(
        since="2026-07-20T00:00:00Z",
        repos={
            "acme/app": {
                "branch": "main",
                "sha": sha,
                "acl_hash": acl_hash,
                "files": ["README.md", "old.md"],
                "issues": [],
                "prs": [],
            }
        },
    )


class _GitHubHarness(ConnectorHarness):
    """Managed GitHub connector behind the REAL framework guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeGitHubConformance()) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeGitHubConformance()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeGitHubConformance
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "140.82.113.4")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("github").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="github-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_GITHUB = _GitHubHarness(
    name="github",
    valid_config={"repos": ["acme/app"]},
    invalid_configs=(
        {},
        {"repos": []},
        {"repos": "acme/app"},
        {"repos": ["not-a-slug"]},
        {"repos": ["acme/../evil"]},
        {"org": ""},
        {
            "repos": ["acme/app"],
            "include_code": False,
            "include_issues": False,
            "include_prs": False,
        },
    ),
    sync_fault_code="github_api_error",
    changes_fault_code="github_api_error",
    start_cursor=_github_cursor(sha="sha-1"),
    expired_cursor=_github_cursor(sha="sha-expired"),
    fault_cursor=_github_cursor(sha="sha-fault"),
    cascade_cursor=_github_cursor(sha="sha-2", acl_hash="stale-acl-hash"),
    cascade_scope_id="repo:acme/app",
    incomplete_cursor=_github_cursor(sha="sha-incomplete"),
    acl_context=_GDRIVE_CTX,
    acl_cases=(
        AclCase(
            label="attested collaborator maps to that user only",
            raw={
                "private": True,
                "permissions": [
                    {
                        "type": "user",
                        "role": "pull",
                        "email": "alice@acme.test",
                        "inherited": False,
                    },
                    {
                        "type": "user",
                        "role": "pull",
                        "email": "bob@acme.test",
                        "inherited": False,
                    },
                ],
            },
            source_allow=frozenset({f"user:{_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="public repo maps to the tenant principal",
            raw={"private": False, "permissions": [{"type": "anyone", "role": "pull"}]},
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="private repo denies contradictory anyone wildcard",
            raw={"private": True, "permissions": [{"type": "anyone", "role": "pull"}]},
            source_allow=frozenset(),
            expected=frozenset(),
        ),
        AclCase(
            label="unexpanded org team grants nobody",
            raw={"private": True, "permissions": [{"type": "team", "role": "pull", "slug": "eng"}]},
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="domain share grants nobody in v1",
            raw={
                "private": True,
                "permissions": [{"type": "domain", "role": "pull", "domain": "acme.test"}],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
        AclCase(
            label="expiring grant denies",
            raw={
                "private": True,
                "permissions": [
                    {
                        "type": "user",
                        "role": "pull",
                        "email": "alice@acme.test",
                        "expires_at": "2030-01-01T00:00:00Z",
                    }
                ],
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
    ),
)


# --- slack -------------------------------------------------------------------

_SLACK_ALICE = uuid.uuid4()
_SLACK_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": _SLACK_ALICE},
    evaluated_at=datetime(2026, 12, 12, tzinfo=UTC),
)

_SLACK_PUB_HASH = _slack_acl_hash(
    {
        "channel_type": "public",
        "is_private": False,
        "grants": [
            {"type": "public", "role": "member"},
            {
                "type": "user",
                "role": "member",
                "email": "alice@acme.test",
                "deleted": False,
                "is_bot": False,
                "inherited": False,
            },
        ],
    }
)
_SLACK_PRIV_HASH = _slack_acl_hash(
    {
        "channel_type": "private",
        "is_private": True,
        "grants": [
            {
                "type": "user",
                "role": "member",
                "email": "alice@acme.test",
                "deleted": False,
                "is_bot": False,
                "inherited": False,
            },
        ],
    }
)


class _FakeSlackHarnessDouble:
    """Minimal offline Slack Web API double for the conformance kit."""

    def __init__(self, *, fail_all: bool = False) -> None:
        self.fail_all = fail_all

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"ok": False, "error": "internal_error"})
        method = request.url.path.rsplit("/", 1)[-1]
        params = request.url.params
        if method == "auth.test":
            return self._json(
                {
                    "ok": True,
                    "url": "https://acme.slack.com/",
                    "team": "Acme",
                    "team_id": "T01ACME",
                    "user_id": "U01ALICE",
                }
            )
        if method == "users.info":
            return self._json(
                {
                    "ok": True,
                    "user": {
                        "id": "U01ALICE",
                        "name": "alice",
                        "deleted": False,
                        "is_bot": False,
                        "profile": {
                            "display_name": "Alice",
                            "email": "alice@acme.test",
                        },
                    },
                }
            )
        if method == "conversations.list":
            return self._json(
                {
                    "ok": True,
                    "channels": [
                        {
                            "id": "C01PUBLIC",
                            "name": "general",
                            "is_channel": True,
                            "is_private": False,
                            "is_archived": False,
                        },
                        {
                            "id": "G02PRIVATE",
                            "name": "secret",
                            "is_group": True,
                            "is_private": True,
                            "is_archived": False,
                        },
                    ],
                    "response_metadata": {"next_cursor": ""},
                }
            )
        if method == "conversations.members":
            return self._json(
                {"ok": True, "members": ["U01ALICE"], "response_metadata": {"next_cursor": ""}}
            )
        if method == "conversations.history":
            cid = params.get("channel", "")
            oldest = params.get("oldest")
            if oldest == "9999999999.000500":
                return httpx.Response(500, json={"ok": False, "error": "transient"})
            if oldest == "9999999999.000888":
                return self._json({"ok": True, "messages": [], "has_more": True})
            if cid == "C01PUBLIC":
                msgs = [
                    {
                        "ts": "1700000100.000100",
                        "user": "U01ALICE",
                        "text": "Hello from public channel",
                    }
                ]
            else:
                msgs = [
                    {
                        "ts": "1700000200.000100",
                        "user": "U01ALICE",
                        "text": "Hello from private channel",
                    }
                ]
            if oldest is not None:
                msgs = [m for m in msgs if float(m["ts"]) > float(oldest)]
            return self._json(
                {
                    "ok": True,
                    "messages": msgs,
                    "has_more": False,
                    "response_metadata": {"next_cursor": ""},
                }
            )
        return httpx.Response(404, json={"ok": False, "error": "unknown"})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


class _SlackHarness(ConnectorHarness):
    """The managed Slack connector harness: OAuth + incremental cursor + ACL mirror."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeSlackHarnessDouble()) as http:
            yield ConnectorRun(http=http, acl_context=_SLACK_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeSlackHarnessDouble(fail_all=True)) as http:
            yield ConnectorRun(http=http, acl_context=_SLACK_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeSlackHarnessDouble
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "54.192.0.1")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("slack").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="conformance-slack-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


def _slack_cursor(
    *,
    pub_oldest: str = "1700000050.000100",
    priv_oldest: str = "1700000150.000100",
    priv_hash: str = _SLACK_PRIV_HASH,
) -> str:
    payload = {
        "channels": {
            "C01PUBLIC": {"oldest": pub_oldest, "acl_hash": _SLACK_PUB_HASH},
            "G02PRIVATE": {"oldest": priv_oldest, "acl_hash": priv_hash},
        }
    }
    return f"slack-v1:{json.dumps(payload, separators=(',', ':'), sort_keys=True)}"


_SLACK = _SlackHarness(
    name="slack",
    valid_config={"mode": "all_channels", "include_private": True, "include_attachments": True},
    invalid_configs=(
        {},
        {"mode": "dms"},
        {"mode": "all_channels", "channel_ids": ["C01PUBLIC"]},
        {"mode": "selected_channels"},
        {"mode": "selected_channels", "channel_ids": []},
        {"mode": "selected_channels", "channel_ids": ["D01DIRECT"]},
    ),
    sync_fault_code="slack_api_error",
    changes_fault_code="slack_api_error",
    start_cursor=_slack_cursor(),
    expired_cursor="legacy-slack-cursor",
    fault_cursor=_slack_cursor(pub_oldest="9999999999.000500"),
    cascade_cursor=_slack_cursor(priv_hash="old-private-acl-hash"),
    cascade_scope_id="G02PRIVATE",
    incomplete_cursor=_slack_cursor(pub_oldest="9999999999.000888"),
    acl_context=_SLACK_CTX,
    acl_cases=(
        AclCase(
            label="private channel attested member maps to that user only",
            raw={
                "channel_type": "private",
                "is_private": True,
                "grants": [
                    {
                        "type": "user",
                        "role": "member",
                        "email": "alice@acme.test",
                        "deleted": False,
                        "is_bot": False,
                        "inherited": False,
                    },
                    {
                        "type": "user",
                        "role": "member",
                        "email": "bob@acme.test",
                        "deleted": False,
                        "is_bot": False,
                        "inherited": False,
                    },
                ],
            },
            source_allow=frozenset({f"user:{_SLACK_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_SLACK_ALICE}"}),
        ),
        AclCase(
            label="public channel maps to the tenant principal",
            raw={
                "channel_type": "public",
                "is_private": False,
                "grants": [{"type": "public", "role": "member"}],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="private channel ignores public grant",
            raw={
                "channel_type": "private",
                "is_private": True,
                "grants": [{"type": "public", "role": "member"}],
            },
            source_allow=frozenset(),
            expected=frozenset(),
        ),
        AclCase(
            label="unexpanded usergroup grants nobody",
            raw={
                "channel_type": "private",
                "is_private": True,
                "grants": [
                    {"type": "usergroup", "role": "member", "handle": "eng", "inherited": False}
                ],
            },
            source_allow=frozenset({f"user:{_SLACK_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="domain grant yields nobody in v1",
            raw={
                "channel_type": "public",
                "is_private": False,
                "grants": [{"type": "domain", "role": "member", "domain": "acme.test"}],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
    ),
)


# --- linear ------------------------------------------------------------------


class _FakeLinear:
    """Minimal scriptable Linear GraphQL double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.fault_since = "2026-07-18T07:00:00Z"
        self.incomplete_since = "2026-07-18T08:00:00Z"
        self.teams: list[dict[str, Any]] = [
            {
                "id": "team-eng",
                "key": "ENG",
                "name": "Engineering",
                "description": "Public engineering team",
                "private": False,
                "archivedAt": None,
                "updatedAt": "2026-07-18T08:30:00Z",
                "members": {
                    "nodes": [
                        {"id": "u1", "email": "alice@acme.test", "active": True, "admin": True}
                    ],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                },
            },
            {
                "id": "team-priv",
                "key": "SEC",
                "name": "Security",
                "description": "Private security team",
                "private": True,
                "archivedAt": None,
                "updatedAt": "2026-07-18T09:30:00Z",
                "members": {
                    "nodes": [
                        {"id": "u1", "email": "alice@acme.test", "active": True, "admin": False},
                        {"id": "u2", "email": "bob@acme.test", "active": True, "admin": False},
                    ],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                },
            },
        ]
        self.issues: list[dict[str, Any]] = [
            {
                "id": "iss-1",
                "identifier": "ENG-1",
                "title": "Conformance issue",
                "description": "Linear conformance body",
                "url": "https://linear.app/acme/issue/ENG-1/conformance-issue",
                "priority": 2,
                "priorityLabel": "High",
                "createdAt": "2026-07-18T09:00:00Z",
                "updatedAt": "2026-07-18T10:30:00Z",
                "archivedAt": None,
                "trashed": False,
                "state": {"name": "In Progress", "type": "started"},
                "assignee": {"id": "u1", "name": "Alice", "email": "alice@acme.test"},
                "creator": {"id": "u1", "name": "Alice", "email": "alice@acme.test"},
                "team": {"id": "team-eng", "key": "ENG", "name": "Engineering", "private": False},
                "project": None,
                "cycle": None,
                "labels": {"nodes": [{"name": "backend"}]},
                "comments": {
                    "nodes": [
                        {
                            "id": "cmt-1",
                            "body": "Looks good",
                            "url": "https://linear.app/acme/issue/ENG-1#comment-cmt-1",
                            "createdAt": "2026-07-18T10:15:00Z",
                            "updatedAt": "2026-07-18T10:15:00Z",
                            "archivedAt": None,
                            "user": {"id": "u1", "name": "Alice", "email": "alice@acme.test"},
                        }
                    ],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                },
            },
            {
                "id": "iss-sec-1",
                "identifier": "SEC-1",
                "title": "Private issue",
                "description": "Secret audit",
                "url": "https://linear.app/acme/issue/SEC-1/private-issue",
                "priority": 1,
                "priorityLabel": "Urgent",
                "createdAt": "2026-07-18T09:00:00Z",
                "updatedAt": "2026-07-18T09:10:00Z",
                "archivedAt": None,
                "trashed": False,
                "state": {"name": "Todo", "type": "unstarted"},
                "assignee": None,
                "creator": None,
                "team": {"id": "team-priv", "key": "SEC", "name": "Security", "private": True},
                "project": None,
                "cycle": None,
                "labels": {"nodes": []},
                "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
            },
        ]

    @staticmethod
    def _conn(nodes: list[dict[str, Any]]) -> dict[str, Any]:
        return {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"error": "linear is unwell"})
        body = json.loads(request.content.decode("utf-8"))
        query = str(body.get("query", ""))
        variables = body.get("variables") if isinstance(body.get("variables"), dict) else {}
        flt = variables.get("filter") if isinstance(variables.get("filter"), dict) else {}
        since = (
            flt.get("updatedAt", {}).get("gte") if isinstance(flt.get("updatedAt"), dict) else None
        )
        if since == self.fault_since:
            return httpx.Response(500, json={"error": "transient"})
        if "query Viewer" in query:
            return httpx.Response(
                200,
                json={
                    "data": {"viewer": {"id": "u1", "email": "admin@acme.test", "name": "Admin"}}
                },
            )
        if "query Teams" in query:
            return httpx.Response(200, json={"data": {"teams": self._conn(self.teams)}})
        if "query Issues" in query:
            if since == self.incomplete_since:
                # Live issue missing team metadata ⇒ rights unprovable ⇒ INCOMPLETE.
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "issues": self._conn(
                                [
                                    {
                                        "id": "iss-mystery",
                                        "identifier": "MYS-1",
                                        "title": "No team",
                                        "updatedAt": "2026-07-18T08:05:00Z",
                                        "trashed": False,
                                        "archivedAt": None,
                                        "team": None,
                                        "comments": self._conn([]),
                                    }
                                ]
                            )
                        }
                    },
                )
            if isinstance(flt.get("team"), dict):
                tid = flt["team"].get("id", {}).get("eq")
                matching = [i for i in self.issues if (i.get("team") or {}).get("id") == tid]
                return httpx.Response(200, json={"data": {"issues": self._conn(matching)}})
            if since == "2026-07-18T10:00:00Z":
                trashed = {
                    "id": "iss-removed",
                    "identifier": "ENG-99",
                    "title": "Removed",
                    "updatedAt": "2026-07-18T10:20:00Z",
                    "trashed": True,
                    "archivedAt": None,
                    "team": {
                        "id": "team-eng",
                        "key": "ENG",
                        "name": "Engineering",
                        "private": False,
                    },
                    "comments": self._conn([]),
                }
                return httpx.Response(
                    200, json={"data": {"issues": self._conn([self.issues[0], trashed])}}
                )
            if since is not None:
                matching = [i for i in self.issues if str(i.get("updatedAt", "")) >= str(since)]
                return httpx.Response(200, json={"data": {"issues": self._conn(matching)}})
            return httpx.Response(200, json={"data": {"issues": self._conn(self.issues)}})
        for field in ("projects", "cycles", "comments"):
            if f"query {field.capitalize()}" in query:
                return httpx.Response(200, json={"data": {field: self._conn([])}})
        return httpx.Response(404, json={"error": "unrouted"})  # pragma: no cover


_LINEAR_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": _ALICE},
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)


class _LinearHarness(ConnectorHarness):
    """The managed Linear connector: OAuth + updatedAt cursor + team ACL mirror."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeLinear()) as http:
            yield ConnectorRun(http=http, acl_context=_LINEAR_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeLinear()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_LINEAR_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeLinear
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "104.18.32.7")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("linear").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="conformance-linear-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_LINEAR = _LinearHarness(
    name="linear",
    valid_config={"workspace_slug": "acme", "team_keys": ["eng", "sec"]},
    invalid_configs=(
        {"unknown_key": True},
        {"team_keys": []},
        {"team_keys": [""]},
        {"team_keys": "ENG"},
        {"workspace_slug": ""},
        {"workspace_slug": "bad slug!"},
        {"include_comments": "yes"},
        {"include_projects": 1},
    ),
    sync_fault_code="linear_api_error",
    changes_fault_code="linear_api_error",
    start_cursor="linear-v1:2026-07-18T10:00:00Z",
    expired_cursor="not-a-linear-cursor",
    fault_cursor="linear-v1:2026-07-18T07:00:00Z",
    cascade_cursor="linear-v1:2026-07-18T09:00:00Z",
    cascade_scope_id="team:team-priv",
    incomplete_cursor="linear-v1:2026-07-18T08:00:00Z",
    acl_context=_LINEAR_CTX,
    acl_cases=(
        AclCase(
            label="private team admits only attested active members",
            raw={
                "private": True,
                "archived": False,
                "grants": [
                    {
                        "type": "user",
                        "role": "member",
                        "email": "alice@acme.test",
                        "active": True,
                        "origin": "direct",
                    },
                    {
                        "type": "user",
                        "role": "member",
                        "email": "bob@acme.test",
                        "active": True,
                        "origin": "direct",
                    },
                ],
            },
            source_allow=frozenset({f"user:{_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="public team maps to tenant principal",
            raw={
                "private": False,
                "archived": False,
                "grants": [
                    {"type": "public", "role": "viewer", "active": True, "origin": "direct"}
                ],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="private team rejects public grant (fail closed)",
            raw={
                "private": True,
                "archived": False,
                "grants": [
                    {"type": "public", "role": "viewer", "active": True, "origin": "direct"}
                ],
            },
            source_allow=frozenset(),
            expected=frozenset(),
        ),
        AclCase(
            label="inactive private-team member grants nobody",
            raw={
                "private": True,
                "archived": False,
                "grants": [
                    {
                        "type": "user",
                        "role": "member",
                        "email": "alice@acme.test",
                        "active": False,
                        "origin": "direct",
                    }
                ],
            },
            source_allow=frozenset(),
            expected=frozenset(),
        ),
    ),
)


# --- gmail -------------------------------------------------------------------


def _gmail_b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


class _FakeGmailConformance:
    """Minimal scriptable Gmail REST v1 double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.email = "alice@acme.test"
        self.history_id = "100"
        self.threads: dict[str, dict[str, Any]] = {
            "thread-conformance": {
                "id": "thread-conformance",
                "historyId": "100",
                "messages": [
                    {
                        "id": "msg-1",
                        "threadId": "thread-conformance",
                        "labelIds": ["INBOX"],
                        "internalDate": "1784368800000",
                        "payload": {
                            "mimeType": "text/plain",
                            "headers": [
                                {"name": "Subject", "value": "Conformance Thread"},
                                {"name": "From", "value": "bob@acme.test"},
                                {"name": "To", "value": "alice@acme.test"},
                                {"name": "Date", "value": "Sat, 18 Jul 2026 10:00:00 +0000"},
                            ],
                            "body": {"data": _gmail_b64url("hello from gmail conformance")},
                        },
                    }
                ],
            }
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"error": "gmail unavailable"})
        path = request.url.path
        params = request.url.params
        if path.endswith("/users/me/profile"):
            return self._json({"emailAddress": self.email, "historyId": self.history_id})
        if path.endswith("/users/me/threads"):
            return self._json(
                {
                    "threads": [
                        {"id": tid, "historyId": t.get("historyId", self.history_id)}
                        for tid, t in self.threads.items()
                    ]
                }
            )
        if "/users/me/threads/" in path:
            tid = path.rsplit("/users/me/threads/", 1)[1]
            thread = self.threads.get(tid)
            if thread is None:
                return httpx.Response(404, json={"error": "not found"})
            return self._json(thread)
        if path.endswith("/users/me/history"):
            start_hid = params.get("startHistoryId", "")
            if start_hid == "1":
                return httpx.Response(404, json={"error": "historyId expired"})
            if start_hid == "2":
                return httpx.Response(500, json={"error": "transient gmail fault"})
            if start_hid == "100":
                return self._json(
                    {
                        "history": [
                            {
                                "id": "101",
                                "messagesAdded": [
                                    {"message": {"id": "msg-1", "threadId": "thread-conformance"}}
                                ],
                            },
                            {
                                "id": "102",
                                "messagesDeleted": [
                                    {"message": {"id": "msg-gone", "threadId": "thread-deleted"}}
                                ],
                            },
                        ],
                        "historyId": "105",
                    }
                )
            if start_hid == "200":
                return self._json(
                    {
                        "history": [
                            {
                                "id": "201",
                                "labelsRemoved": [
                                    {
                                        "message": {
                                            "id": "msg-1",
                                            "threadId": "thread-conformance",
                                        },
                                        "labelIds": ["INBOX"],
                                    }
                                ],
                            }
                        ],
                        "historyId": "205",
                    }
                )
            if start_hid == "300":
                # Opaque history record with no actionable event lists -> INCOMPLETE
                return self._json({"history": [{"id": "301"}], "historyId": "305"})
            next_hid = str(int(start_hid) + 1) if start_hid.isdigit() else "999"
            return self._json({"history": [], "historyId": next_hid})
        return httpx.Response(404, json={"error": "unrouted"})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


_GMAIL_ALICE = uuid.uuid4()
_GMAIL_BOB = uuid.uuid4()
_GMAIL_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _GMAIL_ALICE,
        "bob@acme.test": _GMAIL_BOB,
    },
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)


class _GmailHarness(ConnectorHarness):
    """Managed Gmail connector harness over the real guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeGmailConformance()) as http:
            yield ConnectorRun(http=http, acl_context=_GMAIL_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeGmailConformance()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_GMAIL_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeGmailConformance
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "142.250.4.95")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("gmail").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="gmail-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_GMAIL = _GmailHarness(
    name="gmail",
    valid_config={"label_ids": ["INBOX"], "include_attachments": True},
    invalid_configs=(
        {"unknown_key": "nope"},
        {"label_ids": "INBOX"},
        {"label_ids": ["INBOX OR 1=1"]},
        {"label_ids": ["INBOX"], "exclude_label_ids": ["INBOX"]},
        {"include_attachments": "yes"},
        {"max_threads": 0},
        {"max_threads": True},
        {"query": "bad\nquery"},
    ),
    sync_fault_code="gmail_api_error",
    changes_fault_code="gmail_api_error",
    start_cursor='{"v":1,"history_id":"100","mailbox":"alice@acme.test"}',
    expired_cursor='{"v":1,"history_id":"1","mailbox":"alice@acme.test"}',
    fault_cursor='{"v":1,"history_id":"2","mailbox":"alice@acme.test"}',
    cascade_cursor='{"v":1,"history_id":"200","mailbox":"alice@acme.test"}',
    cascade_scope_id="label:INBOX",
    incomplete_cursor='{"v":1,"history_id":"300","mailbox":"alice@acme.test"}',
    acl_context=_GMAIL_CTX,
    acl_cases=(
        AclCase(
            label="attested mailbox owner maps exclusively to owner principal",
            raw={
                "grants": [
                    {
                        "type": "owner",
                        "role": "owner",
                        "email": "alice@acme.test",
                        "origin": "direct",
                    },
                    {
                        "type": "owner",
                        "role": "owner",
                        "email": "unattested@acme.test",
                        "origin": "direct",
                    },
                ],
                "direct_only": True,
            },
            source_allow=frozenset({f"user:{_GMAIL_ALICE}", "user:<unattested>"}),
            expected=frozenset({f"user:{_GMAIL_ALICE}"}),
        ),
        AclCase(
            label="mailbox delegate fails closed in v1",
            raw={
                "grants": [
                    {
                        "type": "delegate",
                        "role": "reader",
                        "email": "bob@acme.test",
                        "origin": "direct",
                    }
                ],
                "direct_only": True,
            },
            source_allow=frozenset({f"user:{_GMAIL_BOB}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="domain-only grant denies in v1",
            raw={
                "grants": [
                    {
                        "type": "domain",
                        "role": "reader",
                        "domain": "acme.test",
                        "origin": "direct",
                    }
                ],
                "direct_only": True,
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
        AclCase(
            label="unexpanded group grant denies in v1",
            raw={
                "grants": [
                    {
                        "type": "group",
                        "role": "reader",
                        "email": "eng@acme.test",
                        "origin": "direct",
                    }
                ],
                "direct_only": True,
            },
            source_allow=frozenset({f"user:{_GMAIL_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="expiring grant denies (no acl_expires_at in v1)",
            raw={
                "grants": [
                    {
                        "type": "owner",
                        "role": "owner",
                        "email": "alice@acme.test",
                        "origin": "direct",
                        "expirationTime": "2099-01-01T00:00:00Z",
                    }
                ],
                "direct_only": True,
            },
            source_allow=frozenset({f"user:{_GMAIL_ALICE}"}),
            expected=frozenset(),
        ),
    ),
)


# --- msteams -----------------------------------------------------------------


_MSTEAMS_CHANNEL_ID = "19:general@thread.tacv2"
_MSTEAMS_DELTA_BASE = (
    "https://graph.microsoft.com/v1.0/teams/team-1/channels/"
    "19%3Ageneral%40thread.tacv2/messages/delta"
)


class _FakeMsTeams:
    """Minimal scriptable Microsoft Graph v1.0 Teams double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.team_members: list[dict[str, Any]] = [
            {
                "@odata.type": "#microsoft.graph.aadUserConversationMember",
                "id": "mem-alice",
                "email": "alice@acme.test",
                "roles": ["owner"],
            },
            {
                "@odata.type": "#microsoft.graph.aadUserConversationMember",
                "id": "mem-bob",
                "email": "bob@acme.test",
                "roles": [],
            },
        ]
        self.messages: dict[str, dict[str, Any]] = {
            "msg-1": {
                "id": "msg-1",
                "subject": "Release Readiness",
                "messageType": "message",
                "createdDateTime": "2026-07-18T10:00:00Z",
                "lastModifiedDateTime": "2026-07-18T10:05:00Z",
                "from": {"user": {"displayName": "Alice"}},
                "body": {"contentType": "html", "content": "<p>Ready to ship v2.1.</p>"},
                "webUrl": (
                    "https://teams.microsoft.com/l/message/"
                    "19%3Ageneral%40thread.tacv2/msg-1?groupId=team-1"
                ),
            }
        }
        self.replies: dict[str, list[dict[str, Any]]] = {
            "msg-1": [
                {
                    "id": "reply-1",
                    "replyToId": "msg-1",
                    "messageType": "message",
                    "createdDateTime": "2026-07-18T10:06:00Z",
                    "lastModifiedDateTime": "2026-07-18T10:06:00Z",
                    "from": {"user": {"displayName": "Bob"}},
                    "body": {"contentType": "text", "content": "Confirmed, QA is green."},
                }
            ]
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"error": {"code": "InternalServerError"}})
        path = request.url.path
        params = request.url.params
        if path == "/v1.0/me":
            return self._json({"mail": "admin@acme.test", "userPrincipalName": "admin@acme.test"})
        if path == "/v1.0/teams/team-1":
            return self._json({"id": "team-1", "displayName": "Engineering"})
        if path == "/v1.0/teams/team-1/members":
            return self._json({"value": self.team_members})
        if path == "/v1.0/teams/team-1/channels":
            return self._json(
                {
                    "value": [
                        {
                            "id": _MSTEAMS_CHANNEL_ID,
                            "displayName": "General",
                            "membershipType": "standard",
                            "webUrl": (
                                "https://teams.microsoft.com/l/channel/"
                                "19%3Ageneral%40thread.tacv2/General?groupId=team-1"
                            ),
                        }
                    ]
                }
            )
        if path.endswith("/messages/delta"):
            token = params.get("$deltatoken", "")
            if token == "delta-expired":
                return httpx.Response(410, json={"error": {"code": "syncStateNotFound"}})
            if token == "delta-fault":
                return httpx.Response(500, json={"error": {"code": "InternalServerError"}})
            if token == "delta-1":
                return self._json(
                    {
                        "value": [
                            dict(self.messages["msg-1"]),
                            {"id": "msg-removed", "@removed": {"reason": "deleted"}},
                        ],
                        "@odata.deltaLink": f"{_MSTEAMS_DELTA_BASE}?$deltatoken=delta-2",
                    }
                )
            if token == "delta-cascade":
                return self._json(
                    {
                        "value": [],
                        "@odata.deltaLink": f"{_MSTEAMS_DELTA_BASE}?$deltatoken=delta-cascade-next",
                    }
                )
            if token == "delta-incomplete":
                return self._json(
                    {
                        "value": [{"id": "msg-mystery"}],
                        "@odata.deltaLink": (
                            f"{_MSTEAMS_DELTA_BASE}?$deltatoken=delta-incomplete-next"
                        ),
                    }
                )
            if token:
                return self._json(
                    {
                        "value": [],
                        "@odata.deltaLink": f"{_MSTEAMS_DELTA_BASE}?$deltatoken={token}-next",
                    }
                )
            return self._json(
                {
                    "value": list(self.messages.values()),
                    "@odata.deltaLink": f"{_MSTEAMS_DELTA_BASE}?$deltatoken=delta-baseline",
                }
            )
        if path.endswith("/messages"):
            return self._json({"value": list(self.messages.values())})
        if path.endswith("/replies"):
            msg_id = path.split("/messages/")[1].split("/")[0]
            return self._json({"value": self.replies.get(msg_id, [])})
        if path.endswith("/filesFolder"):
            return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
        return httpx.Response(404, json={"error": "unrouted"})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


def _msteams_cursor(delta_token: str, *, membership_hash: str) -> str:
    return json.dumps(
        {
            "v": 1,
            "teams": ["team-1"],
            "channels": {
                f"team-1:{_MSTEAMS_CHANNEL_ID}": {
                    "delta_link": f"{_MSTEAMS_DELTA_BASE}?$deltatoken={delta_token}",
                    "last_modified": "2026-07-18T10:00:00Z",
                    "membership_hash": membership_hash,
                }
            },
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _msteams_matching_hash() -> str:
    from app.connectors.msteams.connector import _compute_membership_hash

    fake = _FakeMsTeams()
    return _compute_membership_hash(
        membership_type="standard",
        team_members=fake.team_members,
        channel_members=[],
    )


_MSTEAMS_ALICE = uuid.uuid4()
_MSTEAMS_BOB = uuid.uuid4()
_MSTEAMS_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _MSTEAMS_ALICE,
        "bob@acme.test": _MSTEAMS_BOB,
    },
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)


class _MsTeamsHarness(ConnectorHarness):
    """Managed Microsoft Teams connector harness over the real guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeMsTeams()) as http:
            yield ConnectorRun(http=http, acl_context=_MSTEAMS_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeMsTeams()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_MSTEAMS_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeMsTeams
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "20.190.159.0")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("msteams").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="msteams-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_MSTEAMS_HASH = _msteams_matching_hash()
_MSTEAMS = _MsTeamsHarness(
    name="msteams",
    valid_config={
        "team_ids": ["team-1"],
        "channel_ids": [_MSTEAMS_CHANNEL_ID],
    },
    invalid_configs=(
        {},
        {"team_ids": []},
        {"team_ids": ["../evil"]},
        {"team_ids": ["team-1"], "channel_ids": []},
        {"team_ids": ["team-1"], "channel_ids": ["bad/channel"]},
        {"team_ids": ["team-1"], "include_private_channels": "yes"},
        {"team_ids": ["team-1"], "unknown_key": True},
    ),
    sync_fault_code="msteams_api_error",
    changes_fault_code="msteams_api_error",
    start_cursor=_msteams_cursor("delta-1", membership_hash=_MSTEAMS_HASH),
    expired_cursor=_msteams_cursor("delta-expired", membership_hash=_MSTEAMS_HASH),
    fault_cursor=_msteams_cursor("delta-fault", membership_hash=_MSTEAMS_HASH),
    cascade_cursor=_msteams_cursor("delta-cascade", membership_hash="stale-membership-hash"),
    cascade_scope_id=f"channel:team-1:{_MSTEAMS_CHANNEL_ID}",
    incomplete_cursor=_msteams_cursor("delta-incomplete", membership_hash=_MSTEAMS_HASH),
    acl_context=_MSTEAMS_CTX,
    acl_cases=(
        AclCase(
            label="standard channel maps attested team members only",
            raw={
                "membership_type": "standard",
                "team_members": [
                    {
                        "@odata.type": "#microsoft.graph.aadUserConversationMember",
                        "email": "alice@acme.test",
                        "roles": ["owner"],
                    },
                    {
                        "@odata.type": "#microsoft.graph.aadUserConversationMember",
                        "email": "unattested@acme.test",
                        "roles": [],
                    },
                ],
                "channel_members": [],
            },
            source_allow=frozenset({f"user:{_MSTEAMS_ALICE}", "user:<unattested>"}),
            expected=frozenset({f"user:{_MSTEAMS_ALICE}"}),
        ),
        AclCase(
            label="org-wide public standard channel maps to tenant",
            raw={
                "membership_type": "standard",
                "team_members": [{"type": "anyone", "roles": []}],
                "channel_members": [],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="private channel restricts strictly to direct channel members (never leaks team)",
            raw={
                "membership_type": "private",
                "team_members": [
                    {"type": "anyone", "roles": []},
                    {
                        "@odata.type": "#microsoft.graph.aadUserConversationMember",
                        "email": "bob@acme.test",
                        "roles": ["owner"],
                    },
                ],
                "channel_members": [
                    {
                        "@odata.type": "#microsoft.graph.aadUserConversationMember",
                        "email": "alice@acme.test",
                        "roles": ["owner"],
                    }
                ],
            },
            source_allow=frozenset({f"user:{_MSTEAMS_ALICE}"}),
            expected=frozenset({f"user:{_MSTEAMS_ALICE}"}),
        ),
        AclCase(
            label="shared channel restricts strictly to direct channel members",
            raw={
                "membership_type": "shared",
                "team_members": [
                    {
                        "@odata.type": "#microsoft.graph.aadUserConversationMember",
                        "email": "bob@acme.test",
                        "roles": [],
                    }
                ],
                "channel_members": [
                    {
                        "@odata.type": "#microsoft.graph.aadUserConversationMember",
                        "email": "alice@acme.test",
                        "roles": [],
                    }
                ],
            },
            source_allow=frozenset({f"user:{_MSTEAMS_ALICE}"}),
            expected=frozenset({f"user:{_MSTEAMS_ALICE}"}),
        ),
        AclCase(
            label="group-only team membership grants nobody in v1",
            raw={
                "membership_type": "standard",
                "team_members": [{"type": "group", "id": "grp-eng", "roles": []}],
                "channel_members": [],
            },
            source_allow=frozenset({f"user:{_MSTEAMS_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="domain-only team membership grants nobody in v1",
            raw={
                "membership_type": "standard",
                "team_members": [{"type": "domain", "domain": "acme.test", "roles": []}],
                "channel_members": [],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
    ),
)


# --- s3_bucket ---------------------------------------------------------------


class _FakeS3Bucket:
    """Minimal scriptable S3-compatible REST double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.objects: dict[str, dict[str, Any]] = {
            "docs/readme.md": {
                "body": b"# Architecture\n\nS3 connector conformance document.",
                "etag": "etag-readme-1",
                "last_modified": "2026-07-18T10:00:00Z",
                "content_type": "text/markdown",
                "metadata": {"lumen-acl-users": "alice@acme.test"},
            },
            "finance/.lumen-acl.json": {
                "body": json.dumps(
                    {
                        "grants": [
                            {
                                "type": "user",
                                "action": "s3:GetObject",
                                "email": "alice@acme.test",
                            }
                        ]
                    }
                ).encode("utf-8"),
                "etag": "etag-fin-pol-2",
                "last_modified": "2026-07-18T11:00:00Z",
                "content_type": "application/json",
                "metadata": {},
            },
            "finance/q3.txt": {
                "body": b"Q3 financial summary.",
                "etag": "etag-q3-1",
                "last_modified": "2026-07-18T10:05:00Z",
                "content_type": "text/plain",
                "metadata": {},
            },
        }
        self.corrupt_policy_on_token = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, text="s3 backend unavailable")
        params = request.url.params
        if params.get("list-type") == "2":
            token = params.get("continuation-token", "")
            if token == "token-expired":
                return httpx.Response(410, text="expired continuation token")
            if token == "token-fault":
                return httpx.Response(500, text="transient listing failure")
            if token == "token-incomplete":
                return self._list_xml(
                    {
                        **self.objects,
                        "broken/.lumen-acl.json": {
                            "body": b"{not-valid-json",
                            "etag": "etag-broken-1",
                            "last_modified": "2026-07-18T12:00:00Z",
                            "content_type": "application/json",
                            "metadata": {},
                        },
                    },
                    prefix=params.get("prefix", ""),
                )
            return self._list_xml(self.objects, prefix=params.get("prefix", ""))

        # Object GET: strip leading /<bucket>/
        raw_path = request.url.path.lstrip("/")
        if "/" in raw_path:
            _bucket, key = raw_path.split("/", 1)
        else:
            key = raw_path
        if key == "broken/.lumen-acl.json":
            return httpx.Response(
                200,
                content=b"{not-valid-json",
                headers={"Content-Type": "application/json", "ETag": '"etag-broken-1"'},
            )
        entry = self.objects.get(key)
        if entry is None:
            return httpx.Response(404, text="NoSuchKey")
        headers = {
            "Content-Type": entry["content_type"],
            "ETag": f'"{entry["etag"]}"',
            "Last-Modified": entry["last_modified"],
        }
        for mk, mv in entry.get("metadata", {}).items():
            headers[f"x-amz-meta-{mk}"] = mv
        return httpx.Response(200, content=entry["body"], headers=headers)

    @staticmethod
    def _list_xml(entries: Mapping[str, dict[str, Any]], *, prefix: str) -> httpx.Response:
        items: list[str] = []
        for key, entry in sorted(entries.items()):
            if prefix and not key.startswith(prefix):
                continue
            body: bytes = entry["body"]
            items.append(
                "<Contents>"
                f"<Key>{key}</Key>"
                f"<LastModified>{entry['last_modified']}</LastModified>"
                f'<ETag>"{entry["etag"]}"</ETag>'
                f"<Size>{len(body)}</Size>"
                "</Contents>"
            )
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            "<Name>acme-docs</Name>"
            f"<Prefix>{prefix}</Prefix>"
            "<IsTruncated>false</IsTruncated>"
            f"{''.join(items)}"
            "</ListBucketResult>"
        )
        return httpx.Response(200, text=xml, headers={"Content-Type": "application/xml"})


_S3_ALICE = uuid.uuid4()
_S3_BOB = uuid.uuid4()
_S3_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _S3_ALICE,
        "bob@acme.test": _S3_BOB,
    },
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)


class _S3BucketHarness(ConnectorHarness):
    """Offline conformance harness for ``s3_bucket`` with egress guard stubbed."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeS3Bucket()) as http:
            yield ConnectorRun(http=http, acl_context=_S3_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeS3Bucket()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_S3_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeS3Bucket
    ) -> AsyncIterator[httpx.AsyncClient]:
        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "52.216.10.20")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(fake.handler),
            timeout=5.0,
            follow_redirects=False,
        )
        try:
            yield client
        finally:
            await client.aclose()


_S3_BUCKET = _S3BucketHarness(
    name="s3_bucket",
    valid_config={
        "provider": "s3",
        "bucket": "acme-docs",
        "endpoint_url": "https://s3.us-east-1.amazonaws.com",
        "prefixes": [""],
        "acl_policy": {
            "grants": [
                {"type": "user", "action": "s3:GetObject", "email": "alice@acme.test"},
                {"type": "user", "action": "s3:GetObject", "email": "bob@acme.test"},
            ]
        },
    },
    invalid_configs=(
        {},
        {"bucket": "INVALID_UPPER"},
        {"bucket": "127.0.0.1"},
        {"provider": "unknown_cloud", "bucket": "acme-docs"},
        {"provider": "r2", "bucket": "acme-docs"},
        {"provider": "s3", "bucket": "acme-docs", "endpoint_url": "http://s3.amazonaws.com"},
        {"provider": "s3", "bucket": "acme-docs", "endpoint_url": "https://127.0.0.1:9000"},
        {
            "provider": "s3",
            "bucket": "acme-docs",
            "endpoint_url": "https://169.254.169.254/latest/meta-data",
        },
        {"provider": "s3", "bucket": "acme-docs", "prefixes": ["../secret"]},
        {"provider": "s3", "bucket": "acme-docs", "prefixes": []},
        {"provider": "s3", "bucket": "acme-docs", "max_object_bytes": 0},
    ),
    sync_fault_code="s3_api_error",
    changes_fault_code="s3_api_error",
    start_cursor=json.dumps(
        {
            "v": 1,
            "provider": "s3",
            "bucket": "acme-docs",
            "prefixes": [""],
            "objects": {
                "docs/readme.md": {
                    "etag": "etag-readme-0",
                    "last_modified": "2026-07-18T09:00:00Z",
                },
                "docs/deleted.txt": {
                    "etag": "etag-gone",
                    "last_modified": "2026-07-18T08:00:00Z",
                },
            },
            "policies": {
                "finance/.lumen-acl.json": {
                    "etag": "etag-fin-pol-2",
                    "last_modified": "2026-07-18T11:00:00Z",
                }
            },
        }
    ),
    expired_cursor=json.dumps(
        {
            "v": 1,
            "provider": "s3",
            "bucket": "acme-docs",
            "prefixes": [""],
            "objects": {},
            "policies": {},
            "continuation_token": "token-expired",
        }
    ),
    fault_cursor=json.dumps(
        {
            "v": 1,
            "provider": "s3",
            "bucket": "acme-docs",
            "prefixes": [""],
            "objects": {},
            "policies": {},
            "continuation_token": "token-fault",
        }
    ),
    cascade_cursor=json.dumps(
        {
            "v": 1,
            "provider": "s3",
            "bucket": "acme-docs",
            "prefixes": [""],
            "objects": {
                "docs/readme.md": {
                    "etag": "etag-readme-1",
                    "last_modified": "2026-07-18T10:00:00Z",
                },
                "finance/q3.txt": {
                    "etag": "etag-q3-1",
                    "last_modified": "2026-07-18T10:05:00Z",
                },
            },
            "policies": {
                "finance/.lumen-acl.json": {
                    "etag": "etag-fin-pol-1",
                    "last_modified": "2026-07-18T10:00:00Z",
                }
            },
        }
    ),
    cascade_scope_id="prefix:finance/",
    incomplete_cursor=json.dumps(
        {
            "v": 1,
            "provider": "s3",
            "bucket": "acme-docs",
            "prefixes": [""],
            "objects": {},
            "policies": {},
            "continuation_token": "token-incomplete",
        }
    ),
    acl_context=_S3_CTX,
    acl_cases=(
        AclCase(
            label="attested bucket reader maps to that user only",
            raw={
                "bucket_grants": [
                    {"type": "user", "action": "s3:GetObject", "email": "alice@acme.test"},
                    {"type": "user", "action": "s3:GetObject", "email": "unattested@acme.test"},
                ],
                "object_grants": [],
            },
            source_allow=frozenset({f"user:{_S3_ALICE}", "user:<unattested>"}),
            expected=frozenset({f"user:{_S3_ALICE}"}),
        ),
        AclCase(
            label="public read bucket without object restriction maps to tenant",
            raw={
                "bucket_grants": [{"type": "public", "action": "s3:GetObject"}],
                "object_grants": [],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="object allow-list intersects bucket policy and never leaks bob",
            raw={
                "bucket_grants": [
                    {"type": "user", "action": "s3:GetObject", "email": "alice@acme.test"},
                    {"type": "user", "action": "s3:GetObject", "email": "bob@acme.test"},
                ],
                "object_grants": [
                    {"type": "user", "action": "s3:GetObject", "email": "alice@acme.test"},
                ],
            },
            source_allow=frozenset({f"user:{_S3_ALICE}"}),
            expected=frozenset({f"user:{_S3_ALICE}"}),
        ),
        AclCase(
            label="direct-only object ignores inherited bucket grants",
            raw={
                "bucket_grants": [
                    {"type": "user", "action": "s3:GetObject", "email": "bob@acme.test"},
                ],
                "object_grants": [
                    {"type": "user", "action": "s3:GetObject", "email": "alice@acme.test"},
                ],
                "inherit_policy": False,
            },
            source_allow=frozenset({f"user:{_S3_ALICE}"}),
            expected=frozenset({f"user:{_S3_ALICE}"}),
        ),
        AclCase(
            label="group-only grant fails closed",
            raw={
                "bucket_grants": [
                    {"type": "group", "action": "s3:GetObject", "group": "finance-team"},
                ],
                "object_grants": [],
            },
            source_allow=frozenset({f"user:{_S3_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="domain-only grant fails closed in v1",
            raw={
                "bucket_grants": [
                    {"type": "domain", "action": "s3:GetObject", "domain": "acme.test"},
                ],
                "object_grants": [],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
    ),
)


# --- gcal --------------------------------------------------------------------

_GCAL_ALICE = uuid.uuid4()
_GCAL_BOB = uuid.uuid4()
_GCAL_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _GCAL_ALICE,
        "bob@acme.test": _GCAL_BOB,
    },
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)

_GCAL_ACL_RULES: list[dict[str, Any]] = [
    {"scope": {"type": "user", "value": "alice@acme.test"}, "role": "owner"},
    {"scope": {"type": "group", "value": "eng@acme.test"}, "role": "reader"},
]


class _FakeGcal:
    """Minimal scriptable Google Calendar REST v3 double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.acl_rules: list[dict[str, Any]] = [dict(r) for r in _GCAL_ACL_RULES]
        self.events: list[dict[str, Any]] = [
            {
                "id": "evt-standup",
                "status": "confirmed",
                "summary": "Weekly Standup",
                "description": "<p>Sync on milestones.</p>",
                "start": {"dateTime": "2026-07-20T09:00:00Z", "timeZone": "UTC"},
                "end": {"dateTime": "2026-07-20T09:30:00Z", "timeZone": "UTC"},
                "updated": "2026-07-18T10:00:00Z",
                "htmlLink": "https://calendar.google.com/calendar/event?eid=evt-standup",
                "hangoutLink": "https://meet.google.com/abc-defg-hij",
                "organizer": {"email": "alice@acme.test", "displayName": "Alice"},
                "attendees": [
                    {
                        "email": "alice@acme.test",
                        "displayName": "Alice",
                        "responseStatus": "accepted",
                    },
                    {
                        "email": "bob@acme.test",
                        "displayName": "Bob",
                        "responseStatus": "tentative",
                    },
                ],
            },
            {
                "id": "evt-private",
                "status": "confirmed",
                "summary": "1:1 Private Review",
                "visibility": "private",
                "start": {"dateTime": "2026-07-20T14:00:00Z"},
                "end": {"dateTime": "2026-07-20T14:30:00Z"},
                "updated": "2026-07-18T10:05:00Z",
                "organizer": {"email": "alice@acme.test"},
                "attendees": [{"email": "alice@acme.test", "responseStatus": "accepted"}],
            },
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"error": "calendar unavailable"})
        path = request.url.path
        params = request.url.params
        if path == "/calendar/v3/calendars/primary":
            return self._json({"id": "alice@acme.test", "summary": "Alice Primary"})
        if path.endswith("/acl"):
            return self._json({"items": self.acl_rules})
        if path.endswith("/events"):
            sync_token = params.get("syncToken")
            if sync_token is None:
                return self._json(
                    {
                        "summary": "Alice Primary",
                        "items": self.events,
                        "nextSyncToken": "gcal-sync-0",
                    }
                )
            if sync_token == "tok-expired":
                return httpx.Response(410, json={"error": "sync token expired"})
            if sync_token == "tok-fault":
                return httpx.Response(500, json={"error": "transient calendar error"})
            if sync_token == "tok-1":
                return self._json(
                    {
                        "summary": "Alice Primary",
                        "items": [
                            dict(self.events[0]),
                            {"id": "evt-cancelled", "status": "cancelled"},
                        ],
                        "nextSyncToken": "tok-2",
                    }
                )
            if sync_token == "tok-cascade":
                return self._json(
                    {
                        "summary": "Alice Primary",
                        "items": [],
                        "nextSyncToken": "tok-cascade-next",
                    }
                )
            if sync_token == "tok-incomplete":
                return self._json(
                    {
                        "summary": "Alice Primary",
                        "items": [{"id": "evt-mystery"}],
                        "nextSyncToken": "tok-incomplete-next",
                    }
                )
            return self._json(
                {
                    "summary": "Alice Primary",
                    "items": [],
                    "nextSyncToken": f"{sync_token}-next",
                }
            )
        return httpx.Response(404, json={"error": "unrouted"})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


def _gcal_cursor(sync_token: str, *, acl_hash: str) -> str:
    return json.dumps(
        {"v": 1, "calendars": {"primary": {"sync_token": sync_token, "acl_hash": acl_hash}}},
        separators=(",", ":"),
        sort_keys=True,
    )


def _gcal_default_acl_hash() -> str:
    from app.connectors.gcal.connector import acl_fingerprint

    return acl_fingerprint(_GCAL_ACL_RULES)


class _GcalHarness(ConnectorHarness):
    """Managed Google Calendar connector harness over the real guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeGcal()) as http:
            yield ConnectorRun(http=http, acl_context=_GCAL_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeGcal()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_GCAL_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeGcal
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "142.250.4.95")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("gcal").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="gcal-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_GCAL_HASH = _gcal_default_acl_hash()

_GCAL = _GcalHarness(
    name="gcal",
    valid_config={"calendar_ids": ["primary"]},
    invalid_configs=(
        {},
        {"calendar_ids": []},
        {"calendar_ids": [""]},
        {"calendar_ids": ["../evil"]},
        {"calendar_ids": ["primary"], "include_description": "yes"},
        {"calendar_ids": ["primary"], "include_attendees": 1},
        {"calendar_ids": ["primary"], "unknown_option": True},
    ),
    sync_fault_code="gcal_api_error",
    changes_fault_code="gcal_api_error",
    start_cursor=_gcal_cursor("tok-1", acl_hash=_GCAL_HASH),
    expired_cursor=_gcal_cursor("tok-expired", acl_hash=_GCAL_HASH),
    fault_cursor=_gcal_cursor("tok-fault", acl_hash=_GCAL_HASH),
    cascade_cursor=_gcal_cursor("tok-cascade", acl_hash="stale-acl-fingerprint"),
    cascade_scope_id="calendar:primary",
    incomplete_cursor=_gcal_cursor("tok-incomplete", acl_hash=_GCAL_HASH),
    acl_context=_GCAL_CTX,
    acl_cases=(
        AclCase(
            label="attested calendar owner and explicit attendee map to those users only",
            raw={
                "calendar_acl": [
                    {"scope": {"type": "user", "value": "alice@acme.test"}, "role": "owner"},
                ],
                "visibility": "default",
                "attendees": [
                    {"email": "bob@acme.test", "responseStatus": "accepted"},
                    {"email": "unattested@acme.test", "responseStatus": "accepted"},
                ],
            },
            source_allow=frozenset(
                {f"user:{_GCAL_ALICE}", f"user:{_GCAL_BOB}", "user:<unattested>"}
            ),
            expected=frozenset({f"user:{_GCAL_ALICE}", f"user:{_GCAL_BOB}"}),
        ),
        AclCase(
            label="public calendar default event maps to tenant",
            raw={
                "calendar_acl": [{"scope": {"type": "default"}, "role": "reader"}],
                "visibility": "public",
                "attendees": [],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="private event restricts to owner/explicit attendees and denies calendar readers",
            raw={
                "calendar_acl": [
                    {"scope": {"type": "default"}, "role": "reader"},
                    {"scope": {"type": "user", "value": "bob@acme.test"}, "role": "reader"},
                ],
                "visibility": "private",
                "attendees": [{"email": "alice@acme.test", "responseStatus": "accepted"}],
            },
            source_allow=frozenset({f"user:{_GCAL_ALICE}"}),
            expected=frozenset({f"user:{_GCAL_ALICE}"}),
        ),
        AclCase(
            label="freeBusyReader calendar rule grants no event content access",
            raw={
                "calendar_acl": [
                    {
                        "scope": {"type": "user", "value": "alice@acme.test"},
                        "role": "freeBusyReader",
                    }
                ],
                "visibility": "default",
                "attendees": [],
            },
            source_allow=frozenset({f"user:{_GCAL_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="domain-only calendar share grants nobody in v1",
            raw={
                "calendar_acl": [
                    {"scope": {"type": "domain", "value": "acme.test"}, "role": "reader"}
                ],
                "visibility": "default",
                "attendees": [],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
    ),
)


# --- salesforce --------------------------------------------------------------


class _FakeSalesforce:
    """Minimal scriptable Salesforce REST/SOQL double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.users: list[dict[str, Any]] = [
            {"Id": "005000000000001AAA", "Email": "alice@acme.test", "IsActive": True},
            {"Id": "005000000000002AAA", "Email": "bob@acme.test", "IsActive": True},
        ]
        self.account: dict[str, Any] = {
            "Id": "001000000000001AAA",
            "Name": "Acme Corp",
            "Industry": "Technology",
            "Description": "Enterprise account",
            "OwnerId": "005000000000001AAA",
            "Owner": {"Email": "alice@acme.test", "IsActive": True},
            "SystemModstamp": "2026-07-18T10:05:00.000+0000",
        }
        self.opportunity: dict[str, Any] = {
            "Id": "006000000000001AAA",
            "Name": "Acme Annual Renewal",
            "StageName": "Negotiation",
            "Amount": 125000,
            "AccountId": "001000000000001AAA",
            "Account": {"Name": "Acme Corp"},
            "OwnerId": "005000000000001AAA",
            "Owner": {"Email": "alice@acme.test", "IsActive": True},
            "SystemModstamp": "2026-07-18T10:06:00.000+0000",
        }
        self.account_shares: list[dict[str, Any]] = [
            {
                "AccountId": "001000000000001AAA",
                "UserOrGroupId": "005000000000001AAA",
                "AccountAccessLevel": "All",
                "RowCause": "Owner",
            },
            {
                "AccountId": "001000000000001AAA",
                "UserOrGroupId": "00G000000000001AAA",
                "AccountAccessLevel": "Read",
                "RowCause": "Rule",
            },
        ]
        self.opp_shares: list[dict[str, Any]] = [
            {
                "OpportunityId": "006000000000001AAA",
                "UserOrGroupId": "005000000000001AAA",
                "OpportunityAccessLevel": "All",
                "RowCause": "Owner",
            }
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json=[{"errorCode": "SERVER_ERROR", "message": "down"}])
        path = request.url.path
        params = request.url.params
        if path.endswith("/services/oauth2/userinfo"):
            return self._json({"email": "admin@acme.test"})
        if path.endswith("/deleted/"):
            start = params.get("start", "")
            if start.startswith("2020-01-01"):
                return httpx.Response(
                    400,
                    json=[
                        {
                            "errorCode": "INVALID_REPLICATION_DATE",
                            "message": "startDate older than 30 days",
                        }
                    ],
                )
            if start.startswith("2021-01-01"):
                return httpx.Response(
                    500, json=[{"errorCode": "SERVER_ERROR", "message": "transient"}]
                )
            if start.startswith("2026-07-18T10:00") and "/Opportunity/" in path:
                return self._json(
                    {
                        "deletedRecords": [
                            {
                                "id": "006000000000099AAA",
                                "deletedDate": "2026-07-18T10:04:00.000+0000",
                            }
                        ]
                    }
                )
            return self._json({"deletedRecords": []})
        if path.endswith("/query"):
            soql = params.get("q", "")
            if "FROM User " in soql:
                return self._json({"done": True, "records": self.users})
            if "FROM AccountShare " in soql:
                return self._json({"done": True, "records": self.account_shares})
            if "FROM OpportunityShare " in soql:
                return self._json({"done": True, "records": self.opp_shares})
            if "FROM Account" in soql:
                if "SystemModstamp >= 2026-07-18T11:00:00Z" in soql:
                    return self._json({"done": True, "records": [dict(self.account)]})
                if "SystemModstamp >= 2026-07-18T12:00:00Z" in soql:
                    return self._json({"done": True, "records": [{"Id": "001000000000088AAA"}]})
                if "SystemModstamp >=" in soql:
                    return self._json({"done": True, "records": []})
                return self._json({"done": True, "records": [dict(self.account)]})
            if "FROM Opportunity" in soql:
                if "AccountId = '001000000000001AAA'" in soql:
                    return self._json({"done": True, "records": [dict(self.opportunity)]})
                if "SystemModstamp >= 2026-07-18T10:00:00Z" in soql:
                    return self._json({"done": True, "records": [dict(self.opportunity)]})
                if "SystemModstamp >=" in soql:
                    return self._json({"done": True, "records": []})
                return self._json({"done": True, "records": [dict(self.opportunity)]})
            return self._json({"done": True, "records": []})
        return httpx.Response(404, json={"error": "unrouted"})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


_SALESFORCE_ALICE = uuid.uuid4()
_SALESFORCE_BOB = uuid.uuid4()
_SALESFORCE_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _SALESFORCE_ALICE,
        "bob@acme.test": _SALESFORCE_BOB,
    },
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)


class _SalesforceHarness(ConnectorHarness):
    """Managed Salesforce connector harness over the real guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeSalesforce()) as http:
            yield ConnectorRun(http=http, acl_context=_SALESFORCE_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeSalesforce()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_SALESFORCE_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeSalesforce
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "13.108.246.34")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("salesforce").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="salesforce-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_SALESFORCE = _SalesforceHarness(
    name="salesforce",
    valid_config={
        "instance_url": "https://login.salesforce.com",
        "objects": ["Account", "Opportunity"],
    },
    invalid_configs=(
        {},
        {"instance_url": ""},
        {"instance_url": "http://acme.my.salesforce.com"},
        {"instance_url": "https://evil.example.com"},
        {"instance_url": "https://acme.salesforce.com.evil.com"},
        {"instance_url": "https://user:pass@acme.my.salesforce.com"},
        {"instance_url": "https://acme.my.salesforce.com", "objects": []},
        {"instance_url": "https://acme.my.salesforce.com", "objects": ["Account OR 1=1"]},
        {"instance_url": "https://acme.my.salesforce.com", "api_version": "../v60"},
        {"instance_url": "https://acme.my.salesforce.com", "lightning_url": "https://evil.com"},
    ),
    sync_fault_code="salesforce_api_error",
    changes_fault_code="salesforce_api_error",
    start_cursor='{"v":1,"objects":{"Account":"2026-07-18T10:00:00Z","Opportunity":"2026-07-18T10:00:00Z"}}',
    expired_cursor='{"v":1,"objects":{"Account":"2020-01-01T00:00:00Z","Opportunity":"2020-01-01T00:00:00Z"}}',
    fault_cursor='{"v":1,"objects":{"Account":"2021-01-01T00:00:00Z","Opportunity":"2021-01-01T00:00:00Z"}}',
    cascade_cursor='{"v":1,"objects":{"Account":"2026-07-18T11:00:00Z","Opportunity":"2026-07-18T11:00:00Z"}}',
    cascade_scope_id="account:001000000000001AAA",
    incomplete_cursor='{"v":1,"objects":{"Account":"2026-07-18T12:00:00Z","Opportunity":"2026-07-18T12:00:00Z"}}',
    acl_context=_SALESFORCE_CTX,
    acl_cases=(
        AclCase(
            label="attested owner/share user maps to that user only",
            raw={
                "grants": [
                    {
                        "principal_type": "user",
                        "email": "alice@acme.test",
                        "access_level": "Owner",
                        "row_cause": "Owner",
                        "direct": True,
                    },
                    {
                        "principal_type": "user",
                        "email": "unattested@acme.test",
                        "access_level": "Read",
                        "row_cause": "Manual",
                        "direct": True,
                    },
                ]
            },
            source_allow=frozenset({f"user:{_SALESFORCE_ALICE}", "user:<unattested>"}),
            expected=frozenset({f"user:{_SALESFORCE_ALICE}"}),
        ),
        AclCase(
            label="public knowledge base maps to tenant principal",
            raw={
                "grants": [
                    {
                        "principal_type": "public",
                        "access_level": "Read",
                        "row_cause": "PublicKnowledgeBase",
                        "direct": True,
                    }
                ]
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="unexpanded role/territory/group sharing rules fail closed",
            raw={
                "grants": [
                    {
                        "principal_type": "role",
                        "principal_id": "00E000000000001AAA",
                        "access_level": "Read",
                        "row_cause": "Rule",
                        "direct": False,
                    },
                    {
                        "principal_type": "territory",
                        "principal_id": "0MI000000000001AAA",
                        "access_level": "Read",
                        "row_cause": "Territory",
                        "direct": False,
                    },
                    {
                        "principal_type": "group",
                        "principal_id": "00G000000000001AAA",
                        "access_level": "Read",
                        "row_cause": "Rule",
                        "direct": False,
                    },
                ]
            },
            source_allow=frozenset({f"user:{_SALESFORCE_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="private note ignores inherited parent shares and admits direct owner only",
            raw={
                "inherited_disabled": True,
                "grants": [
                    {
                        "principal_type": "user",
                        "email": "alice@acme.test",
                        "access_level": "Owner",
                        "row_cause": "Owner",
                        "direct": True,
                    },
                    {
                        "principal_type": "user",
                        "email": "bob@acme.test",
                        "access_level": "Read",
                        "row_cause": "ImplicitParent",
                        "direct": False,
                    },
                ],
            },
            source_allow=frozenset({f"user:{_SALESFORCE_ALICE}"}),
            expected=frozenset({f"user:{_SALESFORCE_ALICE}"}),
        ),
        AclCase(
            label="domain-only portal share grants nobody in v1",
            raw={
                "grants": [
                    {
                        "principal_type": "domain",
                        "domain": "acme.test",
                        "access_level": "Read",
                        "direct": True,
                    }
                ]
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
    ),
)


# --- gitlab ------------------------------------------------------------------


class _FakeGitLab:
    """Minimal scriptable GitLab REST v4 double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.project: dict[str, Any] = {
            "id": 101,
            "name": "platform",
            "path_with_namespace": "acme/platform",
            "visibility": "private",
            "archived": False,
            "default_branch": "main",
            "web_url": "https://gitlab.com/acme/platform",
            "last_activity_at": "2026-07-18T10:05:00Z",
            "namespace": {"id": 50, "kind": "group", "full_path": "acme"},
            "repository_access_level": "enabled",
            "issues_access_level": "enabled",
            "merge_requests_access_level": "enabled",
            "wiki_access_level": "enabled",
            "wiki_enabled": True,
        }
        self.members: list[dict[str, Any]] = [
            {
                "id": 1,
                "username": "alice",
                "email": "alice@acme.test",
                "access_level": 30,
                "state": "active",
                "expires_at": None,
            }
        ]
        self.issue: dict[str, Any] = {
            "id": 1001,
            "iid": 1,
            "title": "Harden gateway timeouts",
            "description": "Ensure bounded upstream timeouts across all connectors.",
            "state": "opened",
            "confidential": False,
            "labels": ["reliability"],
            "updated_at": "2026-07-18T10:05:00Z",
            "web_url": "https://gitlab.com/acme/platform/-/issues/1",
        }
        self.mr: dict[str, Any] = {
            "id": 2001,
            "iid": 7,
            "title": "Add GitLab connector",
            "description": "Implements read-only GitLab sync with ACL mirroring.",
            "state": "merged",
            "source_branch": "feat/gitlab",
            "target_branch": "main",
            "updated_at": "2026-07-18T10:06:00Z",
            "web_url": "https://gitlab.com/acme/platform/-/merge_requests/7",
        }
        self.wiki: dict[str, Any] = {
            "slug": "architecture",
            "title": "Architecture",
            "content": "# Platform Architecture\n\nServices communicate via REST.",
            "updated_at": "2026-07-18T10:04:00Z",
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"message": "gitlab unavailable"})
        path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        params = request.url.params
        if path == "/api/v4/user":
            return self._json({"id": 1, "username": "admin", "email": "admin@acme.test"})
        if path in {"/api/v4/projects/acme%2Fplatform", "/api/v4/projects/101"}:
            return self._json(dict(self.project))
        if path == "/api/v4/projects/101/members/all":
            return self._json(list(self.members))
        if path == "/api/v4/projects/101/repository/tree":
            return self._json(
                [{"id": "abc", "name": "README.md", "type": "blob", "path": "README.md"}]
            )
        if path == "/api/v4/projects/101/repository/files/README.md/raw":
            return httpx.Response(200, content=b"# Platform\n\nGitLab conformance README.")
        if path == "/api/v4/projects/101/repository/commits":
            return self._json([])
        if path == "/api/v4/projects/101/issues":
            updated_after = params.get("updated_after", "")
            if updated_after == "2020-01-01T00:00:00Z":
                return httpx.Response(410, json={"message": "cursor expired"})
            if updated_after == "2021-01-01T00:00:00Z":
                return httpx.Response(500, json={"message": "transient failure"})
            if updated_after == "2026-07-18T10:00:00Z":
                return self._json(
                    [
                        dict(self.issue),
                        {
                            "id": 1002,
                            "iid": 2,
                            "state": "deleted",
                            "updated_at": "2026-07-18T10:07:00Z",
                        },
                    ]
                )
            if updated_after == "2026-07-18T12:00:00Z":
                return self._json([{"mystery": True}])
            if not updated_after:
                return self._json([dict(self.issue)])
            return self._json([])
        if path == "/api/v4/projects/101/issues/1/notes":
            return self._json([])
        if path == "/api/v4/projects/101/merge_requests":
            updated_after = params.get("updated_after", "")
            if not updated_after or updated_after == "2026-07-18T10:00:00Z":
                return self._json([dict(self.mr)])
            return self._json([])
        if path == "/api/v4/projects/101/merge_requests/7/notes":
            return self._json([])
        if path == "/api/v4/projects/101/wikis":
            return self._json([dict(self.wiki)])
        return httpx.Response(404, json={"message": "unrouted"})  # pragma: no cover

    @staticmethod
    def _json(payload: object) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


_GITLAB_ALICE = uuid.uuid4()
_GITLAB_BOB = uuid.uuid4()
_GITLAB_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _GITLAB_ALICE,
        "bob@acme.test": _GITLAB_BOB,
    },
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)


class _GitLabHarness(ConnectorHarness):
    """Managed GitLab connector harness over the real guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeGitLab()) as http:
            yield ConnectorRun(http=http, acl_context=_GITLAB_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeGitLab()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_GITLAB_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeGitLab
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "172.65.251.78")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("gitlab").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="gitlab-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_GITLAB = _GitLabHarness(
    name="gitlab",
    valid_config={"projects": ["acme/platform"]},
    invalid_configs=(
        {},
        {"projects": []},
        {"projects": ["../evil"]},
        {"projects": ["acme/platform?foo=bar"]},
        {"projects": ["acme/platform"], "include_wiki": "yes"},
        {"projects": ["acme/platform"], "unknown_key": True},
    ),
    sync_fault_code="gitlab_api_error",
    changes_fault_code="gitlab_api_error",
    start_cursor=(
        '{"v":1,"projects":{"acme/platform":{"updated_after":"2026-07-18T10:00:00Z",'
        '"project_id":"101"}}}'
    ),
    expired_cursor=(
        '{"v":1,"projects":{"acme/platform":{"updated_after":"2020-01-01T00:00:00Z",'
        '"project_id":"101"}}}'
    ),
    fault_cursor=(
        '{"v":1,"projects":{"acme/platform":{"updated_after":"2021-01-01T00:00:00Z",'
        '"project_id":"101"}}}'
    ),
    cascade_cursor=(
        '{"v":1,"projects":{"acme/platform":{"updated_after":"2026-07-18T10:00:00Z",'
        '"acl_fingerprint":"stale-fingerprint-v0","project_id":"101"}}}'
    ),
    cascade_scope_id="project:101",
    incomplete_cursor=(
        '{"v":1,"projects":{"acme/platform":{"updated_after":"2026-07-18T12:00:00Z",'
        '"project_id":"101"}}}'
    ),
    acl_context=_GITLAB_CTX,
    acl_cases=(
        AclCase(
            label="private project maps attested members only",
            raw={
                "visibility": "private",
                "members": [
                    {
                        "type": "user",
                        "email": "alice@acme.test",
                        "access_level": 30,
                        "state": "active",
                        "expires_at": None,
                    },
                    {
                        "type": "user",
                        "email": "unattested@acme.test",
                        "access_level": 30,
                        "state": "active",
                        "expires_at": None,
                    },
                ],
            },
            source_allow=frozenset({f"user:{_GITLAB_ALICE}", "user:<unattested>"}),
            expected=frozenset({f"user:{_GITLAB_ALICE}"}),
        ),
        AclCase(
            label="public project maps to tenant principal",
            raw={"visibility": "public", "members": []},
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="internal project without explicit members grants nobody in v1",
            raw={"visibility": "internal", "members": []},
            source_allow=frozenset({f"user:{_GITLAB_ALICE}", f"user:{_GITLAB_BOB}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="minimal access (level 5) grants no content read",
            raw={
                "visibility": "private",
                "members": [
                    {
                        "type": "user",
                        "email": "alice@acme.test",
                        "access_level": 5,
                        "state": "active",
                        "expires_at": None,
                    }
                ],
            },
            source_allow=frozenset(),
            expected=frozenset(),
        ),
        AclCase(
            label="confidential issue in public project never leaks tenant or guest",
            raw={
                "visibility": "public",
                "confidential": True,
                "resource_type": "confidential_issue",
                "members": [
                    {
                        "type": "user",
                        "email": "alice@acme.test",
                        "access_level": 20,
                        "state": "active",
                        "expires_at": None,
                    },
                    {
                        "type": "user",
                        "email": "bob@acme.test",
                        "access_level": 10,
                        "state": "active",
                        "expires_at": None,
                    },
                ],
            },
            source_allow=frozenset({f"user:{_GITLAB_ALICE}"}),
            expected=frozenset({f"user:{_GITLAB_ALICE}"}),
        ),
        AclCase(
            label="expiring project membership fails closed in v1",
            raw={
                "visibility": "private",
                "members": [
                    {
                        "type": "user",
                        "email": "alice@acme.test",
                        "access_level": 30,
                        "state": "active",
                        "expires_at": "2030-01-01",
                    }
                ],
            },
            source_allow=frozenset({f"user:{_GITLAB_ALICE}"}),
            expected=frozenset(),
        ),
    ),
)


# --- zendesk -----------------------------------------------------------------


class _FakeZendesk:
    """Minimal scriptable Zendesk REST v2 + Help Center double for conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.users: list[dict[str, Any]] = [
            {"id": 10, "email": "alice@acme.test", "name": "Alice", "role": "agent"},
            {"id": 11, "email": "bob@acme.test", "name": "Bob", "role": "end-user"},
        ]
        self.ticket: dict[str, Any] = {
            "id": 101,
            "subject": "Conformance Ticket",
            "description": "Ticket body for SDK conformance.",
            "status": "open",
            "priority": "normal",
            "is_public": True,
            "assignee_id": 10,
            "requester_id": 11,
            "group_id": 20,
            "brand_id": 5,
            "updated_at": "2026-07-18T10:00:00Z",
        }
        self.article: dict[str, Any] = {
            "id": 5001,
            "title": "Conformance Help Article",
            "body": "<p>Public help center guidance.</p>",
            "locale": "en-us",
            "section_id": 3001,
            "user_segment_id": None,
            "draft": False,
            "html_url": "https://acme.zendesk.com/hc/en-us/articles/5001",
            "updated_at": "2026-07-18T10:05:00Z",
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"error": "zendesk unavailable"})
        path = request.url.path
        params = request.url.params
        if path == "/api/v2/users/me.json":
            return self._json({"user": {"id": 1, "email": "admin@acme.test", "role": "admin"}})
        if path == "/api/v2/incremental/tickets/cursor.json":
            cursor = params.get("cursor")
            if cursor == "cursor-expired":
                return httpx.Response(410, json={"error": "cursor expired"})
            if cursor == "cursor-fault":
                return httpx.Response(500, json={"error": "transient failure"})
            if cursor == "cursor-1":
                return self._json(
                    {
                        "tickets": [dict(self.ticket), {"id": 102, "status": "deleted"}],
                        "users": list(self.users),
                        "after_cursor": "cursor-2",
                        "end_of_stream": True,
                    }
                )
            if cursor == "cursor-cascade":
                return self._json(
                    {
                        "tickets": [],
                        "changed_group_ids": [20],
                        "users": list(self.users),
                        "after_cursor": "cursor-cascade-next",
                        "end_of_stream": True,
                    }
                )
            if cursor == "cursor-incomplete":
                return self._json(
                    {
                        "tickets": [{"id": 999}],
                        "users": list(self.users),
                        "after_cursor": "cursor-incomplete-next",
                        "end_of_stream": True,
                    }
                )
            if cursor is not None:
                return self._json(
                    {
                        "tickets": [],
                        "users": [],
                        "after_cursor": f"{cursor}-next",
                        "end_of_stream": True,
                    }
                )
            return self._json(
                {
                    "tickets": [dict(self.ticket)],
                    "users": list(self.users),
                    "after_cursor": "cursor-baseline",
                    "end_of_stream": True,
                }
            )
        if path.startswith("/api/v2/tickets/") and path.endswith("/comments.json"):
            return self._json(
                {
                    "comments": [
                        {
                            "id": 1,
                            "author_id": 10,
                            "public": True,
                            "body": "Public reply",
                            "created_at": "2026-07-18T10:01:00Z",
                        }
                    ],
                    "users": list(self.users),
                    "meta": {"has_more": False},
                }
            )
        if path == "/api/v2/deleted_tickets.json":
            return self._json({"deleted_tickets": [], "meta": {"has_more": False}})
        if path.startswith("/api/v2/groups/") and path.endswith("/tickets.json"):
            return self._json(
                {
                    "tickets": [dict(self.ticket)],
                    "users": list(self.users),
                    "meta": {"has_more": False},
                }
            )
        if path == "/api/v2/help_center/incremental/articles.json":
            start_time = int(params.get("start_time", "0"))
            if start_time == 0:
                return self._json(
                    {
                        "articles": [dict(self.article)],
                        "end_time": 1_784_368_800,
                        "end_of_stream": True,
                    }
                )
            return self._json({"articles": [], "end_time": start_time, "end_of_stream": True})
        return httpx.Response(404, json={"error": "unrouted"})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


_ZENDESK_ALICE = uuid.uuid4()
_ZENDESK_BOB = uuid.uuid4()
_ZENDESK_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _ZENDESK_ALICE,
        "bob@acme.test": _ZENDESK_BOB,
    },
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)


class _ZendeskHarness(ConnectorHarness):
    """Managed Zendesk connector harness over the real guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeZendesk()) as http:
            yield ConnectorRun(http=http, acl_context=_ZENDESK_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeZendesk()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_ZENDESK_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeZendesk
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector
        from app.core.config import get_settings

        tuned = get_settings().model_copy(update={"zendesk_oauth_subdomain": "acme"})
        monkeypatch.setattr("app.core.config.get_settings", lambda: tuned)
        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "104.16.51.111")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("zendesk").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="zendesk-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_ZENDESK = _ZendeskHarness(
    name="zendesk",
    valid_config={"subdomain": "acme"},
    invalid_configs=(
        {},
        {"subdomain": ""},
        {"subdomain": "acme.zendesk.com"},
        {"subdomain": "https://acme.zendesk.com"},
        {"subdomain": "acme", "brand_ids": [0]},
        {"subdomain": "acme", "include_tickets": False, "include_help_center": False},
        {"subdomain": "acme", "include_internal_comments": "yes"},
    ),
    sync_fault_code="zendesk_api_error",
    changes_fault_code="zendesk_api_error",
    start_cursor=(
        '{"articles_start_time":1784368800,"deleted_tickets_since":"2026-07-18T10:00:00Z",'
        '"subdomain":"acme","tickets_cursor":"cursor-1","tickets_start_time":1784368800,"v":1}'
    ),
    expired_cursor=(
        '{"articles_start_time":1784368800,"deleted_tickets_since":"2026-07-18T10:00:00Z",'
        '"subdomain":"acme","tickets_cursor":"cursor-expired","tickets_start_time":1784368800,"v":1}'
    ),
    fault_cursor=(
        '{"articles_start_time":1784368800,"deleted_tickets_since":"2026-07-18T10:00:00Z",'
        '"subdomain":"acme","tickets_cursor":"cursor-fault","tickets_start_time":1784368800,"v":1}'
    ),
    cascade_cursor=(
        '{"articles_start_time":1784368800,"deleted_tickets_since":"2026-07-18T10:00:00Z",'
        '"subdomain":"acme","tickets_cursor":"cursor-cascade","tickets_start_time":1784368800,"v":1}'
    ),
    cascade_scope_id="group:20",
    incomplete_cursor=(
        '{"articles_start_time":1784368800,"deleted_tickets_since":"2026-07-18T10:00:00Z",'
        '"subdomain":"acme","tickets_cursor":"cursor-incomplete",'
        '"tickets_start_time":1784368800,"v":1}'
    ),
    acl_context=_ZENDESK_CTX,
    acl_cases=(
        AclCase(
            label="public ticket admits attested assignee and requester only",
            raw={
                "resource_type": "ticket",
                "is_public": True,
                "has_internal_comments": False,
                "permissions": [
                    {"type": "user", "role": "assignee", "email": "alice@acme.test"},
                    {"type": "user", "role": "requester", "email": "unattested@acme.test"},
                ],
            },
            source_allow=frozenset({f"user:{_ZENDESK_ALICE}", "user:<unattested>"}),
            expected=frozenset({f"user:{_ZENDESK_ALICE}"}),
        ),
        AclCase(
            label="public Help Center article maps to tenant principal",
            raw={
                "resource_type": "article",
                "visibility": "everyone",
                "permissions": [{"type": "everyone", "role": "viewer"}],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="private ticket with internal notes excludes requester Bob",
            raw={
                "resource_type": "ticket",
                "is_public": False,
                "has_internal_comments": True,
                "permissions": [
                    {
                        "type": "user",
                        "role": "assignee",
                        "email": "alice@acme.test",
                        "inherited": False,
                    },
                    {
                        "type": "user",
                        "role": "requester",
                        "email": "bob@acme.test",
                        "inherited": True,
                    },
                ],
            },
            source_allow=frozenset({f"user:{_ZENDESK_ALICE}"}),
            expected=frozenset({f"user:{_ZENDESK_ALICE}"}),
        ),
        AclCase(
            label="unexpanded agent group ticket fails closed",
            raw={
                "resource_type": "ticket",
                "is_public": False,
                "has_internal_comments": False,
                "permissions": [{"type": "group", "role": "agent", "group_id": 20}],
            },
            source_allow=frozenset({f"user:{_ZENDESK_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="staff Help Center article with group restriction fails closed",
            raw={
                "resource_type": "article",
                "visibility": "staff",
                "user_segment": {"user_type": "staff", "group_ids": [20]},
                "permissions": [{"type": "user", "role": "staff", "email": "alice@acme.test"}],
            },
            source_allow=frozenset({f"user:{_ZENDESK_ALICE}"}),
            expected=frozenset(),
        ),
    ),
)


# --- hubspot -----------------------------------------------------------------

_HUBSPOT_PORTAL_ID = "12345678"
_HUBSPOT_TEAM_FP = _hubspot_team_fingerprint(["alice@acme.test"])
_HUBSPOT_OWNER_FP = _hubspot_owner_fingerprint("alice@acme.test", False, ["team-sales"])


def _hubspot_cursor(
    *,
    modified_at: str,
    team_fp: str = _HUBSPOT_TEAM_FP,
    owner_fp: str = _HUBSPOT_OWNER_FP,
    known_ids: list[str] | None = None,
) -> str:
    return json.dumps(
        {
            "v": 1,
            "portal_id": _HUBSPOT_PORTAL_ID,
            "objects": {
                "companies": {
                    "modified_at": modified_at,
                    "known_ids": known_ids if known_ids is not None else ["101"],
                },
                "knowledge_base": {
                    "modified_at": modified_at,
                    "known_ids": ["kb-1"],
                },
            },
            "team_fingerprints": {"team-sales": team_fp},
            "owner_fingerprints": {"o-alice": owner_fp},
        },
        separators=(",", ":"),
        sort_keys=True,
    )


class _FakeHubSpotConformance:
    """Minimal offline HubSpot CRM v3 & CMS KB double for the SDK conformance kit."""

    def __init__(self) -> None:
        self.fail_all = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"message": "hubspot is unwell"})
        path = request.url.path
        params = request.url.params
        if path == "/settings/v3/users/me":
            return self._json({"email": "admin@acme.test"})
        if path == "/crm/v3/owners":
            return self._json(
                {
                    "results": [
                        {
                            "id": "o-alice",
                            "email": "alice@acme.test",
                            "userId": "u-alice",
                            "archived": False,
                            "teams": [{"id": "team-sales", "name": "Sales"}],
                        }
                    ]
                }
            )
        if path == "/settings/v3/users":
            return self._json(
                {
                    "results": [
                        {
                            "id": "u-alice",
                            "email": "alice@acme.test",
                            "primaryTeamId": "team-sales",
                        }
                    ]
                }
            )
        if path == "/settings/v3/users/teams":
            return self._json(
                {
                    "results": [
                        {
                            "id": "team-sales",
                            "name": "Sales",
                            "userIds": ["u-alice"],
                        }
                    ]
                }
            )
        company = {
            "id": "101",
            "properties": {
                "name": "Conformance Acme Co",
                "domain": "acme.test",
                "hubspot_owner_id": "o-alice",
                "hubspot_team_id": "team-sales",
                "hs_lastmodifieddate": "2026-07-18T10:30:00Z",
            },
        }
        if path == "/crm/v3/objects/companies":
            if params.get("archived") == "true":
                return self._json({"results": [{"id": "102", "archived": True}]})
            return self._json({"results": [company]})
        if path == "/crm/v3/objects/companies/search":
            body = json.loads(request.content.decode("utf-8") or "{}")
            val = ""
            for grp in body.get("filterGroups", []):
                for flt in grp.get("filters", []):
                    val = str(flt.get("value", ""))
            # 2026-01-01T00:00:00Z -> 1767225600000 (transient fault)
            if val == "1767225600000":
                return httpx.Response(500, json={"message": "transient fault"})
            # 2026-02-02T00:00:00Z -> 1769990400000 (unprovable metadata -> INCOMPLETE)
            if val == "1769990400000":
                return self._json({"results": [{"id": "999"}]})
            return self._json({"results": [company]})
        if path == "/cms/v3/knowledge-base/articles":
            return self._json(
                {
                    "results": [
                        {
                            "id": "kb-1",
                            "name": "Public KB Guide",
                            "articleBody": "<p>Help center guide.</p>",
                            "state": "PUBLISHED",
                            "access": "PUBLIC",
                            "updatedAt": "2026-07-18T10:30:00Z",
                        }
                    ]
                }
            )
        return httpx.Response(404, json={"message": "unrouted"})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


class _HubSpotHarness(ConnectorHarness):
    """Managed HubSpot harness behind the real guarded OAuth client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeHubSpotConformance()) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeHubSpotConformance()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeHubSpotConformance
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda _host: "104.16.250.5")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, _ip: url)
        spec = get_connector("hubspot").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="hubspot-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_HUBSPOT = _HubSpotHarness(
    name="hubspot",
    valid_config={
        "portal_id": _HUBSPOT_PORTAL_ID,
        "object_types": ["companies", "knowledge_base"],
    },
    invalid_configs=(
        {},
        {"portal_id": ""},
        {"portal_id": "not-numeric"},
        {"portal_id": _HUBSPOT_PORTAL_ID, "object_types": []},
        {"portal_id": _HUBSPOT_PORTAL_ID, "object_types": ["unknown_obj"]},
        {"portal_id": _HUBSPOT_PORTAL_ID, "kb_base_url": "http://kb.acme.test"},
        {"portal_id": _HUBSPOT_PORTAL_ID, "team_ids": []},
    ),
    sync_fault_code="hubspot_api_error",
    changes_fault_code="hubspot_api_error",
    start_cursor=_hubspot_cursor(modified_at="2026-07-18T10:00:00Z", known_ids=["101", "102"]),
    expired_cursor="corrupt-hubspot-cursor",
    fault_cursor=_hubspot_cursor(modified_at="2026-01-01T00:00:00Z"),
    cascade_cursor=_hubspot_cursor(
        modified_at="2026-07-18T10:00:00Z",
        team_fp="stale-team-fingerprint",
    ),
    cascade_scope_id="team:team-sales",
    incomplete_cursor=_hubspot_cursor(modified_at="2026-02-02T00:00:00Z"),
    acl_context=_GDRIVE_CTX,
    acl_cases=(
        AclCase(
            label="attested CRM owner maps to that user only",
            raw={
                "grants": [
                    {
                        "type": "owner",
                        "role": "owner",
                        "email": "alice@acme.test",
                        "inherited": False,
                    },
                    {
                        "type": "owner",
                        "role": "owner",
                        "email": "bob@acme.test",
                        "inherited": False,
                    },
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="public KB article maps to tenant principal",
            raw={"grants": [{"type": "public", "role": "read", "inherited": False}]},
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="resolved team expands attested member",
            raw={
                "grants": [
                    {
                        "type": "team",
                        "role": "team_member",
                        "team_id": "team-sales",
                        "resolved": True,
                        "members": [{"email": "alice@acme.test"}],
                        "inherited": True,
                    }
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="unmapped team fails closed",
            raw={
                "grants": [
                    {
                        "type": "team",
                        "role": "team_member",
                        "team_id": "team-missing",
                        "resolved": False,
                        "inherited": True,
                    }
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="owner_only suppresses inherited team access",
            raw={
                "owner_only": True,
                "grants": [
                    {
                        "type": "team",
                        "role": "team_member",
                        "team_id": "team-sales",
                        "resolved": True,
                        "members": [{"email": "alice@acme.test"}],
                        "inherited": True,
                    }
                ],
            },
            source_allow=frozenset(),
            expected=frozenset(),
        ),
        AclCase(
            label="archived object denies everyone",
            raw={
                "archived": True,
                "grants": [{"type": "owner", "role": "owner", "email": "alice@acme.test"}],
            },
            source_allow=frozenset(),
            expected=frozenset(),
        ),
    ),
)


# --- dropbox -----------------------------------------------------------------


class _FakeDropbox:
    """Minimal scriptable Dropbox HTTP API v2 double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.folder_members: dict[str, dict[str, Any]] = {
            "sf-eng": {
                "users": [
                    {
                        "access_type": {".tag": "editor"},
                        "user": {"email": "alice@acme.test"},
                        "is_inherited": False,
                    }
                ],
                "groups": [
                    {
                        "access_type": {".tag": "viewer"},
                        "group": {"group_id": "g:eng", "group_name": "Engineering"},
                        "is_inherited": False,
                    }
                ],
                "invitees": [],
            }
        }
        self.entries: list[dict[str, Any]] = [
            {
                ".tag": "folder",
                "id": "id:folder-eng",
                "name": "Engineering",
                "path_lower": "/engineering",
                "path_display": "/Engineering",
                "sharing_info": {"shared_folder_id": "sf-eng", "read_only": False},
            },
            {
                ".tag": "file",
                "id": "id:file-spec",
                "name": "Spec.md",
                "path_lower": "/engineering/spec.md",
                "path_display": "/Engineering/Spec.md",
                "server_modified": "2026-07-18T10:00:00Z",
                "size": 24,
                "is_downloadable": True,
                "sharing_info": {"parent_shared_folder_id": "sf-eng", "read_only": False},
            },
            {
                ".tag": "file",
                "id": "id:paper-plan",
                "name": "Q3 Plan.paper",
                "path_lower": "/engineering/q3 plan.paper",
                "path_display": "/Engineering/Q3 Plan.paper",
                "server_modified": "2026-07-18T10:05:00Z",
                "is_downloadable": False,
                "export_info": {"export_as": "markdown"},
                "sharing_info": {"parent_shared_folder_id": "sf-eng", "read_only": False},
            },
        ]
        self.downloads: dict[str, bytes] = {
            "id:file-spec": b"# Dropbox Spec\nDetails.",
            "/engineering/spec.md": b"# Dropbox Spec\nDetails.",
        }
        self.exports: dict[str, bytes] = {
            "id:paper-plan": b"# Q3 Plan\nDropbox Paper doc.",
            "/engineering/q3 plan.paper": b"# Q3 Plan\nDropbox Paper doc.",
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"error_summary": "internal_error"})
        path = request.url.path
        if path == "/2/users/get_current_account":
            return self._json({"email": "admin@acme.test", "email_verified": True})
        if path == "/2/files/list_folder/get_latest_cursor":
            return self._json({"cursor": "dbx-baseline-0"})
        if path == "/2/files/list_folder":
            return self._json(
                {"entries": self.entries, "cursor": "dbx-baseline-0", "has_more": False}
            )
        if path == "/2/files/list_folder/continue":
            body = json.loads(request.content.decode("utf-8"))
            token = str(body.get("cursor", ""))
            if token == "dbx-expired":
                return httpx.Response(
                    409,
                    json={"error_summary": "reset/...", "error": {".tag": "reset"}},
                )
            if token == "dbx-fault":
                return httpx.Response(500, json={"error_summary": "transient_error"})
            if token == "dbx-cursor-1":
                return self._json(
                    {
                        "entries": [
                            self.entries[1],
                            {
                                ".tag": "deleted",
                                "name": "Old.md",
                                "path_lower": "/engineering/old.md",
                                "path_display": "/Engineering/Old.md",
                            },
                        ],
                        "cursor": "dbx-cursor-2",
                        "has_more": False,
                    }
                )
            if token == "dbx-cursor-cascade":
                return self._json(
                    {
                        "entries": [self.entries[0]],
                        "cursor": "dbx-cursor-cascade-next",
                        "has_more": False,
                    }
                )
            if token == "dbx-cursor-incomplete":
                return self._json(
                    {
                        "entries": [{".tag": "file", "id": "id:missing-path"}],
                        "cursor": "dbx-cursor-incomplete-next",
                        "has_more": False,
                    }
                )
            return self._json({"entries": [], "cursor": f"{token}-next", "has_more": False})
        if path == "/2/sharing/list_folder_members":
            body = json.loads(request.content.decode("utf-8"))
            sf_id = str(body.get("shared_folder_id", ""))
            return self._json(
                self.folder_members.get(sf_id, {"users": [], "groups": [], "invitees": []})
            )
        if path == "/2/sharing/list_file_members":
            return self._json({"users": [], "groups": [], "invitees": []})
        if path == "/2/files/download":
            arg = json.loads(request.headers.get("Dropbox-API-Arg", "{}"))
            target = str(arg.get("path", ""))
            return httpx.Response(200, content=self.downloads.get(target, b""))
        if path == "/2/files/export":
            arg = json.loads(request.headers.get("Dropbox-API-Arg", "{}"))
            target = str(arg.get("path", ""))
            return httpx.Response(200, content=self.exports.get(target, b""))
        return httpx.Response(404, json={"error_summary": "unrouted"})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


class _DropboxHarness(ConnectorHarness):
    """Managed Dropbox Business connector harness over the real guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeDropbox()) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeDropbox()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeDropbox
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "162.125.1.18")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("dropbox").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="dropbox-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_DROPBOX = _DropboxHarness(
    name="dropbox",
    valid_config={"path": "/Engineering"},
    invalid_configs=(
        {},
        {"path": 123},
        {"path": "Engineering"},
        {"path": "/Engineering/../Secrets"},
        {"path": "", "namespace_id": "../evil"},
        {"path": "", "include_paper": "yes"},
        {"path": "", "unknown_option": True},
    ),
    sync_fault_code="dropbox_api_error",
    changes_fault_code="dropbox_api_error",
    start_cursor=_encode_dropbox_cursor(
        dropbox_cursor="dbx-cursor-1",
        shared_folder_hashes={},
        shared_folder_paths={"sf-eng": "/engineering"},
    ),
    expired_cursor=_encode_dropbox_cursor(
        dropbox_cursor="dbx-expired",
        shared_folder_hashes={},
        shared_folder_paths={},
    ),
    fault_cursor=_encode_dropbox_cursor(
        dropbox_cursor="dbx-fault",
        shared_folder_hashes={},
        shared_folder_paths={},
    ),
    cascade_cursor=_encode_dropbox_cursor(
        dropbox_cursor="dbx-cursor-cascade",
        shared_folder_hashes={"sf-eng": "stale-hash"},
        shared_folder_paths={"sf-eng": "/engineering"},
    ),
    cascade_scope_id="shared_folder:sf-eng",
    incomplete_cursor=_encode_dropbox_cursor(
        dropbox_cursor="dbx-cursor-incomplete",
        shared_folder_hashes={},
        shared_folder_paths={},
    ),
    acl_context=_GDRIVE_CTX,
    acl_cases=(
        AclCase(
            label="attested shared-folder member maps to that user only",
            raw={
                "permissions": [
                    {
                        "type": "user",
                        "role": "editor",
                        "email": "alice@acme.test",
                        "inherited": False,
                    },
                    {
                        "type": "user",
                        "role": "viewer",
                        "email": "bob@acme.test",
                        "inherited": False,
                    },
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="unrestricted anyone maps to tenant principal",
            raw={"permissions": [{"type": "anyone", "role": "viewer"}]},
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="dropbox public link fails closed (INV-2)",
            raw={"permissions": [{"type": "public_link", "role": "viewer"}]},
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
        AclCase(
            label="unexpanded dropbox group grants nobody",
            raw={"permissions": [{"type": "group", "role": "viewer", "group_id": "g:eng"}]},
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="team/domain share grants nobody in v1",
            raw={"permissions": [{"type": "domain", "role": "viewer", "domain": "acme.test"}]},
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
        AclCase(
            label="expiring grant grants nobody",
            raw={
                "permissions": [
                    {
                        "type": "user",
                        "role": "viewer",
                        "email": "alice@acme.test",
                        "expires_at": "2030-01-01T00:00:00Z",
                    }
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
    ),
)


# --- box ---------------------------------------------------------------------


def _box_cursor(stream_position: str, folder_ids: list[str] | None = None) -> str:
    return json.dumps(
        {
            "v": 1,
            "stream_position": stream_position,
            "folder_ids": sorted(folder_ids if folder_ids is not None else ["100"]),
        },
        separators=(",", ":"),
        sort_keys=True,
    )


class _FakeBoxConformance:
    """Minimal offline Box Content API v2 double for the SDK conformance kit."""

    def __init__(self) -> None:
        self.fail_all = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"type": "error", "message": "box is unwell"})
        path = request.url.path
        params = request.url.params
        if path == "/2.0/users/me":
            return self._json({"type": "user", "id": "u-admin", "login": "admin@acme.test"})
        if path == "/2.0/events":
            pos = params.get("stream_position", "")
            if pos == "now":
                return self._json({"chunk_size": 0, "next_stream_position": "1000", "entries": []})
            if pos == "pos-expired":
                return httpx.Response(410, json={"message": "cursor expired"})
            if pos == "pos-fault":
                return httpx.Response(500, json={"message": "transient error"})
            if pos == "pos-start":
                return self._json(
                    {
                        "chunk_size": 2,
                        "next_stream_position": "pos-next",
                        "entries": [
                            {
                                "event_id": "evt-upload",
                                "event_type": "ITEM_UPLOAD",
                                "source": {"type": "file", "id": "5001", "item_status": "active"},
                            },
                            {
                                "event_id": "evt-trash",
                                "event_type": "ITEM_TRASH",
                                "source": {"type": "file", "id": "5002", "item_status": "trashed"},
                            },
                        ],
                    }
                )
            if pos == "pos-cascade":
                return self._json(
                    {
                        "chunk_size": 1,
                        "next_stream_position": "pos-after-cascade",
                        "entries": [
                            {
                                "event_id": "evt-collab",
                                "event_type": "COLLAB_REMOVE",
                                "source": {
                                    "type": "collaboration",
                                    "id": "collab-1",
                                    "item": {"type": "folder", "id": "100"},
                                },
                            }
                        ],
                    }
                )
            if pos == "pos-incomplete":
                return self._json(
                    {
                        "chunk_size": 1,
                        "next_stream_position": "pos-after-incomplete",
                        "entries": [
                            {
                                "event_id": "evt-mystery",
                                "event_type": "ITEM_UPLOAD",
                                "source": {},
                            }
                        ],
                    }
                )
            return self._json({"chunk_size": 0, "next_stream_position": pos, "entries": []})
        if path == "/2.0/folders/100":
            return self._json(
                {
                    "id": "100",
                    "type": "folder",
                    "name": "Engineering",
                    "item_status": "active",
                    "parent": {"type": "folder", "id": "0", "name": "All Files"},
                    "path_collection": {
                        "total_count": 1,
                        "entries": [{"type": "folder", "id": "0", "name": "All Files"}],
                    },
                }
            )
        if path == "/2.0/folders/100/items":
            return self._json({"entries": [self._sample_file()], "total_count": 1})
        if path == "/2.0/folders/100/collaborations":
            return self._json(
                {
                    "entries": [
                        {
                            "role": "viewer",
                            "status": "accepted",
                            "expires_at": None,
                            "accessible_by": {"type": "user", "login": "alice@acme.test"},
                        }
                    ]
                }
            )
        if path == "/2.0/files/5001":
            return self._json(self._sample_file())
        if path == "/2.0/files/5001/content":
            return httpx.Response(200, content=b"Box conformance content.")
        if path == "/2.0/files/5001/collaborations":
            return self._json({"entries": []})
        if path == "/2.0/files/5001/comments":
            return self._json({"entries": [], "total_count": 0})
        if path == "/2.0/files/5001/metadata":
            return self._json({"entries": []})
        return httpx.Response(404, json={"message": f"unrouted {path}"})

    @staticmethod
    def _sample_file() -> dict[str, Any]:
        return {
            "id": "5001",
            "type": "file",
            "name": "handbook.txt",
            "extension": "txt",
            "size": 24,
            "modified_at": "2026-07-18T10:00:00Z",
            "content_modified_at": "2026-07-18T10:00:00Z",
            "item_status": "active",
            "parent": {"type": "folder", "id": "100", "name": "Engineering"},
            "path_collection": {
                "total_count": 2,
                "entries": [
                    {"type": "folder", "id": "0", "name": "All Files"},
                    {"type": "folder", "id": "100", "name": "Engineering"},
                ],
            },
            "owned_by": {"type": "user", "id": "u-alice", "login": "alice@acme.test"},
            "shared_link": None,
        }

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


class _BoxHarness(ConnectorHarness):
    """Managed Box connector harness over the real framework-guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeBoxConformance()) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeBoxConformance()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeBoxConformance
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "74.112.186.157")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("box").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="box-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_BOX = _BoxHarness(
    name="box",
    valid_config={"folder_ids": ["100"]},
    invalid_configs=(
        {},
        {"folder_ids": []},
        {"folder_ids": ["not-numeric"]},
        {"folder_ids": ["../100"]},
        {"folder_ids": ["100"], "site_url": "http://app.box.com"},
        {"folder_ids": ["100"], "include_comments": "yes"},
    ),
    sync_fault_code="box_api_error",
    changes_fault_code="box_api_error",
    start_cursor=_box_cursor("pos-start"),
    expired_cursor=_box_cursor("pos-expired"),
    fault_cursor=_box_cursor("pos-fault"),
    cascade_cursor=_box_cursor("pos-cascade"),
    cascade_scope_id="folder:100",
    incomplete_cursor=_box_cursor("pos-incomplete"),
    acl_context=_GDRIVE_CTX,
    acl_cases=(
        AclCase(
            label="attested collaborator maps to that user only",
            raw={
                "collaborations": [
                    {
                        "role": "viewer",
                        "status": "accepted",
                        "accessible_by": {"type": "user", "login": "alice@acme.test"},
                    },
                    {
                        "role": "viewer",
                        "status": "accepted",
                        "accessible_by": {"type": "user", "login": "bob@acme.test"},
                    },
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="open shared link fails closed in v1",
            raw={
                "collaborations": [],
                "shared_link": {
                    "access": "open",
                    "effective_access": "open",
                    "is_password_enabled": False,
                },
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
        AclCase(
            label="unexpanded enterprise group fails closed",
            raw={
                "collaborations": [
                    {
                        "role": "viewer",
                        "status": "accepted",
                        "accessible_by": {"type": "group", "name": "box-eng"},
                    }
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="uploader role grants no content read access",
            raw={
                "collaborations": [
                    {
                        "role": "uploader",
                        "status": "accepted",
                        "accessible_by": {"type": "user", "login": "alice@acme.test"},
                    }
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
    ),
)


# --- asana -------------------------------------------------------------------


class _FakeAsana:
    """Minimal scriptable Asana REST v1.0 double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.project: dict[str, Any] = {
            "gid": "proj-1",
            "name": "Conformance Project",
            "notes": "Project overview.",
            "privacy_setting": "private_to_members",
            "public": False,
            "archived": False,
            "permalink_url": "https://app.asana.com/0/proj-1/list",
            "modified_at": "2026-07-18T10:00:00Z",
            "workspace": {"gid": "ws-1", "name": "Acme Workspace"},
        }
        self.memberships: list[dict[str, Any]] = [
            {
                "gid": "mem-alice",
                "member": {
                    "gid": "u-alice",
                    "name": "Alice",
                    "email": "alice@acme.test",
                    "resource_type": "user",
                },
                "access_level": "editor",
            }
        ]
        self.tasks: dict[str, dict[str, Any]] = {
            "task-1": {
                "gid": "task-1",
                "name": "Conformance Task",
                "notes": "Task details.",
                "completed": False,
                "modified_at": "2026-07-18T10:05:00Z",
                "permalink_url": "https://app.asana.com/0/proj-1/task-1/f",
                "followers": [],
            }
        }
        self.events_pages: dict[str, dict[str, Any]] = {
            "tok-1": {
                "data": [
                    {"action": "changed", "resource": {"gid": "task-1", "resource_type": "task"}},
                    {
                        "action": "deleted",
                        "resource": {"gid": "task-gone", "resource_type": "task"},
                    },
                ],
                "sync": "tok-2",
                "has_more": False,
            },
            "tok-cascade": {
                "data": [
                    {
                        "action": "changed",
                        "resource": {"gid": "proj-1", "resource_type": "project_membership"},
                    }
                ],
                "sync": "tok-cascade-next",
                "has_more": False,
            },
            "tok-incomplete": {
                "data": [{"action": "changed", "resource": {"gid": "", "resource_type": "task"}}],
                "sync": "tok-incomplete-next",
                "has_more": False,
            },
        }
        self.expired_tokens: set[str] = {"tok-expired"}
        self.fault_tokens: set[str] = {"tok-fault"}

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"errors": [{"message": "asana unavailable"}]})
        path = request.url.path
        params = request.url.params
        if path == "/api/1.0/users/me":
            return self._json({"data": {"gid": "me-1", "email": "admin@acme.test"}})
        if path == "/api/1.0/workspaces/ws-1":
            return self._json({"data": {"gid": "ws-1", "name": "Acme Workspace"}})
        if path == "/api/1.0/projects/proj-1":
            return self._json({"data": dict(self.project)})
        if path == "/api/1.0/projects/proj-1/project_memberships":
            return self._json({"data": list(self.memberships), "next_page": None})
        if path == "/api/1.0/projects/proj-1/tasks":
            return self._json({"data": list(self.tasks.values()), "next_page": None})
        if path == "/api/1.0/tasks/task-1":
            return self._json({"data": dict(self.tasks["task-1"])})
        if path.endswith("/stories"):
            return self._json({"data": [], "next_page": None})
        if path.endswith("/attachments"):
            return self._json({"data": [], "next_page": None})
        if path == "/api/1.0/events":
            tok = params.get("sync")
            if tok is None:
                return httpx.Response(
                    412,
                    content=json.dumps({"errors": [{"message": "sync"}], "sync": "tok-baseline"}),
                    headers={"content-type": "application/json"},
                )
            if tok in self.expired_tokens:
                return httpx.Response(412, json={"errors": [{"message": "expired"}]})
            if tok in self.fault_tokens:
                return httpx.Response(500, json={"errors": [{"message": "transient"}]})
            page = self.events_pages.get(tok)
            if page is None:
                page = {"data": [], "sync": f"{tok}-next", "has_more": False}
            return self._json(page)
        return httpx.Response(404, json={"errors": [{"message": "unrouted"}]})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


_ASANA_PROJECT_ACL_HASH = _hash_asana_acl(
    {
        "privacy_setting": "private_to_members",
        "public": False,
        "permissions": [
            {
                "type": "user",
                "role": "editor",
                "email": "alice@acme.test",
                "inherited": False,
            }
        ],
    }
)


def _asana_cursor(token: str, *, acl_hash: str = _ASANA_PROJECT_ACL_HASH) -> str:
    return _encode_asana_cursor(
        workspace_gid="ws-1",
        since="2026-07-18T10:00:00Z",
        projects={
            "proj-1": {
                "sync_token": token,
                "acl_hash": acl_hash,
                "task_gids": ["task-1"],
            }
        },
    )


class _AsanaHarness(ConnectorHarness):
    """Managed Asana connector harness over the real guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeAsana()) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeAsana()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeAsana
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "52.22.14.1")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("asana").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="asana-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_ASANA = _AsanaHarness(
    name="asana",
    valid_config={"workspace_gid": "ws-1", "project_gids": ["proj-1"]},
    invalid_configs=(
        {},
        {"workspace_gid": ""},
        {"workspace_gid": "../evil"},
        {"workspace_gid": "ws-1", "project_gids": []},
        {"workspace_gid": "ws-1", "project_gids": ["bad/gid"]},
        {"workspace_gid": "ws-1", "include_comments": "yes"},
        {"workspace_gid": "ws-1", "unknown": True},
    ),
    sync_fault_code="asana_api_error",
    changes_fault_code="asana_api_error",
    start_cursor=_asana_cursor("tok-1"),
    expired_cursor=_asana_cursor("tok-expired"),
    fault_cursor=_asana_cursor("tok-fault"),
    cascade_cursor=_asana_cursor("tok-cascade"),
    cascade_scope_id="project:proj-1",
    incomplete_cursor=_asana_cursor("tok-incomplete"),
    acl_context=_GDRIVE_CTX,
    acl_cases=(
        AclCase(
            label="attested private project member maps to that user only",
            raw={
                "privacy_setting": "private_to_members",
                "public": False,
                "permissions": [
                    {"type": "user", "role": "editor", "email": "alice@acme.test"},
                    {"type": "user", "role": "editor", "email": "bob@acme.test"},
                ],
            },
            source_allow=frozenset({f"user:{_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="public workspace project maps to the tenant principal",
            raw={
                "privacy_setting": "public_to_workspace",
                "public": True,
                "permissions": [{"type": "anyone", "role": "viewer"}],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="private project denies contradictory anyone wildcard",
            raw={
                "privacy_setting": "private_to_members",
                "public": False,
                "permissions": [{"type": "anyone", "role": "viewer"}],
            },
            source_allow=frozenset(),
            expected=frozenset(),
        ),
        AclCase(
            label="unexpanded team grants nobody",
            raw={
                "privacy_setting": "private_to_team",
                "public": False,
                "permissions": [{"type": "team", "role": "editor", "name": "eng"}],
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="task follower intersection narrows public project to attested follower",
            raw={
                "privacy_setting": "public_to_workspace",
                "public": True,
                "permissions": [{"type": "anyone", "role": "viewer"}],
                "restrict_to_followers": True,
                "task_followers": [{"type": "user", "role": "viewer", "email": "alice@acme.test"}],
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
    ),
)


# --- servicenow --------------------------------------------------------------


class _FakeServiceNow:
    """Minimal scriptable ServiceNow Table API double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.users: dict[str, dict[str, Any]] = {
            "u-alice": {
                "sys_id": "u-alice",
                "email": "alice@acme.test",
                "user_name": "alice",
                "name": "Alice",
                "active": "true",
            },
            "u-bob": {
                "sys_id": "u-bob",
                "email": "bob@acme.test",
                "user_name": "bob",
                "name": "Bob",
                "active": "true",
            },
            "u-admin": {
                "sys_id": "u-admin",
                "email": "admin@acme.test",
                "user_name": "admin",
                "name": "Admin",
                "active": "true",
            },
        }
        self.kb_bases: dict[str, dict[str, Any]] = {
            "kb-base-eng": {
                "sys_id": "kb-base-eng",
                "title": "Engineering KB",
                "active": "true",
                "can_read_user_criteria": "uc-alice",
                "cannot_read_user_criteria": "",
                "sys_updated_on": "2026-07-18 09:00:00",
            },
        }
        self.user_criteria: dict[str, dict[str, Any]] = {
            "uc-alice": {
                "sys_id": "uc-alice",
                "name": "Alice Readers",
                "active": "true",
                "user": "u-alice",
                "group": "",
                "role": "",
                "company": "",
                "department": "",
                "location": "",
                "match_all": "false",
                "advanced": "false",
                "script": "",
                "sys_updated_on": "2026-07-18 09:00:00",
            },
        }
        self.kb_articles: dict[str, dict[str, Any]] = {
            "kb-1": {
                "sys_id": "kb-1",
                "number": "KB0010001",
                "short_description": "VPN Runbook",
                "text": "<h2>Steps</h2><p>Connect to corporate VPN.</p>",
                "kb_knowledge_base": {"value": "kb-base-eng", "display_value": "Engineering KB"},
                "kb_category": {"value": "cat-net", "display_value": "Networking"},
                "workflow_state": "published",
                "active": "true",
                "author": {"value": "u-alice", "display_value": "Alice"},
                "can_read_user_criteria": "",
                "cannot_read_user_criteria": "",
                "sys_updated_on": "2026-07-18 10:05:00",
            },
        }
        self.incidents: dict[str, dict[str, Any]] = {
            "inc-1": {
                "sys_id": "inc-1",
                "number": "INC0010001",
                "short_description": "Database latency spike",
                "description": "Elevated p99 query latency on primary replica.",
                "comments": "Investigating slow index scan.",
                "state": {"value": "2", "display_value": "In Progress"},
                "priority": {"value": "2", "display_value": "2 - High"},
                "caller_id": {"value": "u-alice", "display_value": "Alice"},
                "assigned_to": {"value": "u-bob", "display_value": "Bob"},
                "assignment_group": {"value": "grp-db", "display_value": "Database Ops"},
                "watch_list": "",
                "opened_by": {"value": "u-alice", "display_value": "Alice"},
                "active": "true",
                "sys_updated_on": "2026-07-18 10:06:00",
            },
        }
        self.changes: dict[str, dict[str, Any]] = {
            "chg-1": {
                "sys_id": "chg-1",
                "number": "CHG0010001",
                "short_description": "Upgrade Postgres minor version",
                "description": "Planned maintenance upgrade.",
                "justification": "Security patches.",
                "implementation_plan": "Fail over to standby, upgrade, fail back.",
                "backout_plan": "Restore snapshot.",
                "test_plan": "Run smoke queries.",
                "comments": "CAB approved.",
                "state": {"value": "-2", "display_value": "Scheduled"},
                "type": {"value": "normal", "display_value": "Normal"},
                "risk": {"value": "3", "display_value": "Moderate"},
                "priority": {"value": "3", "display_value": "3 - Moderate"},
                "requested_by": {"value": "u-alice", "display_value": "Alice"},
                "assigned_to": "",
                "assignment_group": {"value": "grp-db", "display_value": "Database Ops"},
                "watch_list": "",
                "opened_by": {"value": "u-alice", "display_value": "Alice"},
                "active": "true",
                "sys_updated_on": "2026-07-18 10:07:00",
            },
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"error": {"message": "servicenow unavailable"}})
        path = request.url.path
        query = request.url.params.get("sysparm_query", "")

        if "2020-01-01 00:00:00" in query:
            return httpx.Response(410, json={"error": {"message": "cursor expired"}})
        if "2021-01-01 00:00:00" in query:
            return httpx.Response(500, json={"error": {"message": "transient upstream fault"}})

        if path.endswith("/api/now/table/sys_user"):
            if "gs.getUserName()" in query:
                return self._rows([self.users["u-admin"]])
            if "sys_idIN" in query:
                ids = query.split("sys_idIN", 1)[1].split("^", 1)[0].split(",")
                return self._rows([self.users[uid] for uid in ids if uid in self.users])
            return self._rows(list(self.users.values()))

        if path.endswith("/api/now/table/sys_audit_delete"):
            if "2026-07-18 10:00:00" in query:
                return self._rows(
                    [
                        {
                            "sys_id": "del-1",
                            "tablename": "incident",
                            "documentkey": "inc-removed",
                            "sys_created_on": "2026-07-18 10:08:00",
                        }
                    ]
                )
            return self._rows([])

        if path.endswith("/api/now/table/kb_knowledge_base"):
            if "2026-07-18 11:00:00" in query:
                updated_base = {
                    **self.kb_bases["kb-base-eng"],
                    "sys_updated_on": "2026-07-18 11:05:00",
                }
                return self._rows([updated_base])
            if "sys_updated_on>=" in query:
                return self._rows([])
            return self._rows(list(self.kb_bases.values()))

        if path.endswith("/api/now/table/user_criteria"):
            if "sys_idIN" in query:
                ids = query.split("sys_idIN", 1)[1].split("^", 1)[0].split(",")
                matched = [self.user_criteria[cid] for cid in ids if cid in self.user_criteria]
                return self._rows(matched)
            return self._rows([])

        if path.endswith("/api/now/table/kb_knowledge"):
            if "kb_knowledge_base=kb-base-eng" in query:
                return self._rows(list(self.kb_articles.values()))
            if "2026-07-18 12:00:00" in query:
                return self._rows([{"sys_id": "kb-mystery"}])
            if "2026-07-18 10:00:00" in query:
                return self._rows(list(self.kb_articles.values()))
            if "sys_updated_on>=" in query:
                return self._rows([])
            return self._rows(list(self.kb_articles.values()))

        if path.endswith("/api/now/table/incident"):
            if "2026-07-18 10:00:00" in query:
                return self._rows(list(self.incidents.values()))
            if "sys_updated_on>=" in query:
                return self._rows([])
            return self._rows(list(self.incidents.values()))

        if path.endswith("/api/now/table/change_request"):
            if "2026-07-18 10:00:00" in query:
                return self._rows(list(self.changes.values()))
            if "sys_updated_on>=" in query:
                return self._rows([])
            return self._rows(list(self.changes.values()))

        return httpx.Response(404, json={"error": "unrouted"})  # pragma: no cover

    @staticmethod
    def _rows(rows: list[dict[str, Any]]) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps({"result": rows}),
            headers={
                "content-type": "application/json",
                "X-Total-Count": str(len(rows)),
            },
        )


_SERVICENOW_ALICE = uuid.uuid4()
_SERVICENOW_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": _SERVICENOW_ALICE},
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)


class _ServiceNowHarness(ConnectorHarness):
    """Managed ServiceNow connector harness over the real guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeServiceNow()) as http:
            yield ConnectorRun(http=http, acl_context=_SERVICENOW_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeServiceNow()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_SERVICENOW_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeServiceNow
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "199.91.138.10")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("servicenow").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="servicenow-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_SERVICENOW = _ServiceNowHarness(
    name="servicenow",
    valid_config={
        "instance_host": "instance.service-now.com",
        "tables": ["kb_knowledge", "incident", "change_request"],
    },
    invalid_configs=(
        {"instance_host": ""},
        {"instance_host": "https://acme.service-now.com"},
        {"instance_host": "evil.example.com"},
        {"instance_host": "acme.service-now.com:8443"},
        {"tables": []},
        {"tables": ["sys_user"]},
        {"kb_base_ids": ["bad;query"]},
        {"include_comments": "yes"},
        {"unknown_key": True},
    ),
    sync_fault_code="servicenow_api_error",
    changes_fault_code="servicenow_api_error",
    start_cursor='{"v":1,"since":"2026-07-18T10:00:00Z"}',
    expired_cursor='{"v":1,"since":"2020-01-01T00:00:00Z"}',
    fault_cursor='{"v":1,"since":"2021-01-01T00:00:00Z"}',
    cascade_cursor='{"v":1,"since":"2026-07-18T11:00:00Z"}',
    cascade_scope_id="kb_base:kb-base-eng",
    incomplete_cursor='{"v":1,"since":"2026-07-18T12:00:00Z"}',
    acl_context=_SERVICENOW_CTX,
    acl_cases=(
        AclCase(
            label="attested KB user-criteria reader maps to that user only",
            raw={
                "record_type": "kb_knowledge",
                "active": True,
                "direct_only": False,
                "grants": [
                    {
                        "type": "user",
                        "role": "reader",
                        "email": "alice@acme.test",
                        "active": True,
                        "origin": "direct",
                    },
                    {
                        "type": "user",
                        "role": "reader",
                        "email": "bob@acme.test",
                        "active": True,
                        "origin": "direct",
                    },
                ],
                "cannot_read": [],
            },
            source_allow=frozenset({f"user:{_SERVICENOW_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_SERVICENOW_ALICE}"}),
        ),
        AclCase(
            label="unrestricted published KB article maps to tenant",
            raw={
                "record_type": "kb_knowledge",
                "active": True,
                "direct_only": False,
                "grants": [
                    {"type": "public", "role": "reader", "active": True, "origin": "inherited"}
                ],
                "cannot_read": [],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="unexpanded assignment_group on incident grants nobody",
            raw={
                "record_type": "incident",
                "active": True,
                "direct_only": False,
                "grants": [
                    {
                        "type": "group",
                        "role": "assigned_to",
                        "group_id": "grp-db",
                        "active": True,
                        "origin": "direct",
                    }
                ],
                "cannot_read": [],
            },
            source_allow=frozenset({f"user:{_SERVICENOW_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="incident rejects public grant (fail closed)",
            raw={
                "record_type": "incident",
                "active": True,
                "direct_only": False,
                "grants": [
                    {"type": "public", "role": "caller", "active": True, "origin": "direct"}
                ],
                "cannot_read": [],
            },
            source_allow=frozenset(),
            expected=frozenset(),
        ),
        AclCase(
            label="cannot_read user exclusion on public KB fails closed",
            raw={
                "record_type": "kb_knowledge",
                "active": True,
                "direct_only": False,
                "grants": [
                    {"type": "public", "role": "reader", "active": True, "origin": "inherited"}
                ],
                "cannot_read": [{"type": "user", "email": "alice@acme.test", "active": True}],
            },
            source_allow=frozenset(),
            expected=frozenset(),
        ),
        AclCase(
            label="scripted/advanced user criteria fails closed to nobody",
            raw={
                "record_type": "kb_knowledge",
                "active": True,
                "direct_only": False,
                "grants": [
                    {
                        "type": "criteria_advanced",
                        "role": "reader",
                        "active": True,
                        "origin": "direct",
                    }
                ],
                "cannot_read": [],
            },
            source_allow=frozenset({f"user:{_SERVICENOW_ALICE}"}),
            expected=frozenset(),
        ),
    ),
)


# --- intercom ----------------------------------------------------------------


class _FakeIntercom:
    """Minimal scriptable Intercom REST v2.11 double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.fault_since = 1752800000
        self.incomplete_since = 1752810000
        self.normal_since = 1752832800
        self.admins: list[dict[str, Any]] = [
            {
                "id": "admin-alice",
                "type": "admin",
                "name": "Alice Support",
                "email": "alice@acme.test",
                "has_inbox_seat": True,
            },
            {
                "id": "admin-bob",
                "type": "admin",
                "name": "Bob Billing",
                "email": "bob@acme.test",
                "has_inbox_seat": True,
            },
        ]
        self.teams: list[dict[str, Any]] = [
            {
                "id": "team-support",
                "type": "team",
                "name": "Support",
                "admin_ids": ["admin-alice", "admin-bob"],
            },
            {
                "id": "team-billing",
                "type": "team",
                "name": "Billing",
                "admin_ids": ["admin-bob"],
            },
        ]
        self.conversations: dict[str, dict[str, Any]] = {
            "conv-1": {
                "id": "conv-1",
                "title": "SSO login troubleshooting",
                "state": "open",
                "created_at": 1752830000,
                "updated_at": 1752834000,
                "team_assignee_id": "team-support",
                "admin_assignee_id": "admin-alice",
                "source": {
                    "type": "conversation",
                    "subject": "Cannot sign in",
                    "body": "<p>Our team cannot log in via SSO.</p>",
                    "author": {"type": "user", "name": "Customer"},
                },
                "conversation_parts": {
                    "conversation_parts": [
                        {
                            "id": "part-1",
                            "part_type": "note",
                            "body": "<p>Internal check: Okta cert expired.</p>",
                            "author": {"type": "admin", "id": "admin-alice", "name": "Alice"},
                        }
                    ]
                },
            }
        }
        self.tickets: dict[str, dict[str, Any]] = {
            "tick-1": {
                "id": "tick-1",
                "ticket_state": "in_progress",
                "open": True,
                "category": "Customer",
                "created_at": 1752831000,
                "updated_at": 1752834100,
                "team_assignee_id": "team-support",
                "admin_assignee_id": "admin-alice",
                "ticket_attributes": {
                    "_default_title_": "Enterprise SCIM provisioning",
                    "_default_description_": "<p>Enable SCIM group sync.</p>",
                },
                "ticket_parts": {"ticket_parts": []},
            }
        }
        self.articles: list[dict[str, Any]] = [
            {
                "id": "art-1",
                "type": "article",
                "title": "Resetting your password",
                "description": "Self-service password reset guide",
                "body": "<h1>Reset Password</h1><p>Click Forgot Password on login.</p>",
                "state": "published",
                "url": "https://help.acme.test/en/articles/art-1-reset-password",
                "parent_id": "col-auth",
                "created_at": 1752820000,
                "updated_at": 1752834200,
            }
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"type": "error.list", "errors": [{"code": "server"}]})
        path = request.url.path
        if path == "/me":
            return httpx.Response(
                200,
                json={
                    "id": "admin-alice",
                    "email": "admin@acme.test",
                    "app": {"id_code": "acme123", "name": "Acme"},
                },
            )
        if path == "/admins":
            return httpx.Response(200, json={"type": "admin.list", "admins": self.admins})
        if path == "/teams":
            return httpx.Response(200, json={"type": "team.list", "teams": self.teams})
        if path == "/conversations":
            return httpx.Response(
                200,
                json={
                    "type": "conversation.list",
                    "conversations": list(self.conversations.values()),
                    "pages": {},
                },
            )
        if path == "/conversations/search":
            body = json.loads(request.content.decode("utf-8"))
            query = body.get("query") if isinstance(body.get("query"), dict) else {}
            field = query.get("field")
            value = query.get("value")
            if field == "updated_at":
                if value == self.fault_since:
                    return httpx.Response(500, json={"errors": [{"code": "transient"}]})
                if value == self.incomplete_since:
                    return httpx.Response(
                        200,
                        json={
                            "conversations": [{"id": "conv-mystery"}],
                            "pages": {},
                        },
                    )
                if value == self.normal_since:
                    return httpx.Response(
                        200,
                        json={
                            "conversations": [
                                dict(self.conversations["conv-1"]),
                                {
                                    "id": "conv-removed",
                                    "state": "deleted",
                                    "updated_at": 1752834500,
                                },
                            ],
                            "pages": {},
                        },
                    )
                matching = [
                    c
                    for c in self.conversations.values()
                    if int(c.get("updated_at", 0)) >= int(value or 0)
                ]
                return httpx.Response(200, json={"conversations": matching, "pages": {}})
            if field == "team_assignee_id":
                matching = [
                    c for c in self.conversations.values() if c.get("team_assignee_id") == value
                ]
                return httpx.Response(200, json={"conversations": matching, "pages": {}})
            return httpx.Response(200, json={"conversations": [], "pages": {}})
        if path.startswith("/conversations/"):
            conv_id = path.rsplit("/", 1)[1]
            conv = self.conversations.get(conv_id)
            if conv is None:
                return httpx.Response(404, json={"errors": [{"code": "not_found"}]})
            return httpx.Response(200, json=dict(conv))
        if path == "/tickets/search":
            body = json.loads(request.content.decode("utf-8"))
            query = body.get("query") if isinstance(body.get("query"), dict) else {}
            field = query.get("field")
            value = query.get("value")
            if field == "created_at":
                return httpx.Response(
                    200, json={"tickets": list(self.tickets.values()), "pages": {}}
                )
            if field == "team_assignee_id":
                matching = [t for t in self.tickets.values() if t.get("team_assignee_id") == value]
                return httpx.Response(200, json={"tickets": matching, "pages": {}})
            if field == "updated_at":
                matching = [
                    t
                    for t in self.tickets.values()
                    if int(t.get("updated_at", 0)) >= int(value or 0)
                ]
                return httpx.Response(200, json={"tickets": matching, "pages": {}})
            return httpx.Response(200, json={"tickets": [], "pages": {}})
        if path.startswith("/tickets/"):
            ticket_id = path.rsplit("/", 1)[1]
            ticket = self.tickets.get(ticket_id)
            if ticket is None:
                return httpx.Response(404, json={"errors": [{"code": "not_found"}]})
            return httpx.Response(200, json=dict(ticket))
        if path == "/articles":
            return httpx.Response(
                200,
                json={
                    "type": "list",
                    "data": self.articles,
                    "pages": {"page": 1, "total_pages": 1},
                },
            )
        return httpx.Response(404, json={"error": "unrouted"})  # pragma: no cover


_INTERCOM_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": _ALICE},
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)
_INTERCOM_SUPPORT_HASH = _intercom_acl_hash(frozenset({f"user:{_ALICE}"}))
_INTERCOM_BILLING_HASH = _intercom_acl_hash(frozenset())


class _IntercomHarness(ConnectorHarness):
    """Managed Intercom connector: OAuth + updated_at cursor + team inbox ACL mirror."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeIntercom()) as http:
            yield ConnectorRun(http=http, acl_context=_INTERCOM_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeIntercom()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_INTERCOM_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeIntercom
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "34.197.76.213")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("intercom").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="conformance-intercom-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_INTERCOM = _IntercomHarness(
    name="intercom",
    valid_config={"app_id": "acme123", "team_ids": ["team-support"]},
    invalid_configs=(
        {"unknown_key": True},
        {"app_id": ""},
        {"app_id": "../evil"},
        {"team_ids": []},
        {"team_ids": [""]},
        {"team_ids": "team-support"},
        {"include_conversations": "yes"},
        {"include_notes": 1},
        {
            "include_conversations": False,
            "include_tickets": False,
            "include_articles": False,
        },
    ),
    sync_fault_code="intercom_api_error",
    changes_fault_code="intercom_api_error",
    start_cursor=_encode_intercom_cursor(
        updated_at=1752832800,
        team_hashes={
            "team-support": _INTERCOM_SUPPORT_HASH,
            "team-billing": _INTERCOM_BILLING_HASH,
        },
        article_ids=("art-1",),
    ),
    expired_cursor="not-an-intercom-cursor",
    fault_cursor=_encode_intercom_cursor(
        updated_at=1752800000,
        team_hashes={
            "team-support": _INTERCOM_SUPPORT_HASH,
            "team-billing": _INTERCOM_BILLING_HASH,
        },
        article_ids=("art-1",),
    ),
    cascade_cursor=_encode_intercom_cursor(
        updated_at=1752835000,
        team_hashes={
            "team-support": "stale-team-hash",
            "team-billing": _INTERCOM_BILLING_HASH,
        },
        article_ids=("art-1",),
    ),
    cascade_scope_id="team:team-support",
    incomplete_cursor=_encode_intercom_cursor(
        updated_at=1752810000,
        team_hashes={
            "team-support": _INTERCOM_SUPPORT_HASH,
            "team-billing": _INTERCOM_BILLING_HASH,
        },
        article_ids=("art-1",),
    ),
    acl_context=_INTERCOM_CTX,
    acl_cases=(
        AclCase(
            label="team inbox conversation admits only attested active teammates",
            raw={
                "visibility": "restricted",
                "resource_type": "conversation",
                "archived": False,
                "grants": [
                    {
                        "type": "user",
                        "role": "teammate",
                        "email": "alice@acme.test",
                        "active": True,
                        "origin": "direct",
                    },
                    {
                        "type": "user",
                        "role": "teammate",
                        "email": "bob@acme.test",
                        "active": True,
                        "origin": "direct",
                    },
                ],
            },
            source_allow=frozenset({f"user:{_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="published public Help Center article maps to tenant principal",
            raw={
                "visibility": "public",
                "resource_type": "article",
                "archived": False,
                "grants": [
                    {"type": "public", "role": "viewer", "active": True, "origin": "direct"}
                ],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="conversation rejects public grant (fail closed)",
            raw={
                "visibility": "public",
                "resource_type": "conversation",
                "archived": False,
                "grants": [
                    {"type": "public", "role": "viewer", "active": True, "origin": "direct"}
                ],
            },
            source_allow=frozenset(),
            expected=frozenset(),
        ),
        AclCase(
            label="unexpanded team inbox fails closed",
            raw={
                "visibility": "restricted",
                "resource_type": "conversation",
                "unexpanded": True,
                "grants": [
                    {
                        "type": "team",
                        "role": "teammate",
                        "team_id": "team-unknown",
                        "active": True,
                        "origin": "direct",
                    }
                ],
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
    ),
)


# --- figma -------------------------------------------------------------------

_FIGMA_TEAM_PERMS: dict[str, Any] = {
    "members": [{"type": "user", "role": "editor", "email": "alice@acme.test"}]
}
_FIGMA_PROJ_PERMS: dict[str, Any] = {
    "members": [{"type": "user", "role": "viewer", "email": "alice@acme.test"}]
}
_FIGMA_TEAM_HASH = _hash_figma_permissions(_FIGMA_TEAM_PERMS)
_FIGMA_PROJ_HASH = _hash_figma_permissions(_FIGMA_PROJ_PERMS)


class _FakeFigmaConformance:
    """Minimal scriptable Figma REST v1 double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"err": "figma is unwell"})
        path = request.url.path
        if path == "/v1/me":
            return self._json({"id": "u-admin", "email": "admin@acme.test"})
        if path == "/v1/teams/team-1/projects":
            return self._json(
                {
                    "name": "Acme Design",
                    "projects": [{"id": "proj-1", "name": "Design System"}],
                }
            )
        if path == "/v1/teams/team-1/permissions":
            return self._json(_FIGMA_TEAM_PERMS)
        if path == "/v1/projects/proj-1/permissions":
            return self._json(_FIGMA_PROJ_PERMS)
        if path == "/v1/projects/proj-1/files":
            ims = request.headers.get("If-Modified-Since")
            if ims == "2020-01-01T00:00:00Z":
                return httpx.Response(410, json={"err": "cursor expired"})
            if ims == "2021-01-01T00:00:00Z":
                return httpx.Response(500, json={"err": "transient figma fault"})
            if ims == "2022-01-01T00:00:00Z":
                # Malformed listing entry (missing key) -> PageIntegrity.INCOMPLETE.
                return self._json({"name": "Design System", "files": [{"name": "Broken"}]})
            return self._json(
                {
                    "name": "Design System",
                    "files": [
                        {
                            "key": "file-conformance",
                            "name": "Conformance Kit",
                            "last_modified": "2026-07-18T10:30:00Z",
                            "version": "102",
                        }
                    ],
                }
            )
        if path == "/v1/files/file-conformance":
            return self._json(
                {
                    "name": "Conformance Kit",
                    "lastModified": "2026-07-18T10:30:00Z",
                    "version": "102",
                    "document": {
                        "id": "0:0",
                        "name": "Document",
                        "type": "DOCUMENT",
                        "children": [
                            {
                                "id": "1:1",
                                "name": "Tokens",
                                "type": "CANVAS",
                                "children": [
                                    {
                                        "id": "2:1",
                                        "name": "Palette",
                                        "type": "FRAME",
                                        "children": [
                                            {
                                                "id": "3:1",
                                                "name": "Title",
                                                "type": "TEXT",
                                                "characters": "Figma conformance text",
                                            }
                                        ],
                                    }
                                ],
                            }
                        ],
                    },
                    "components": {"10:1": {"name": "Button", "description": "Primary CTA button"}},
                }
            )
        if path == "/v1/files/file-conformance/comments":
            return self._json(
                {
                    "comments": [
                        {
                            "id": "c-1",
                            "message": "Approved for release.",
                            "created_at": "2026-07-18T10:25:00Z",
                            "user": {"handle": "Alice", "email": "alice@acme.test"},
                        }
                    ]
                }
            )
        return httpx.Response(404, json={"err": f"unrouted: {path}"})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


def _figma_cursor(
    *,
    since: str = "2026-07-18T10:00:00Z",
    proj_hash: str = _FIGMA_PROJ_HASH,
    files: dict[str, _FigmaFileCursorEntry] | None = None,
) -> str:
    file_map = (
        files
        if files is not None
        else {
            "file-conformance": _FigmaFileCursorEntry(
                last_modified="2026-07-18T09:00:00Z", version="101"
            ),
            "file-removed": _FigmaFileCursorEntry(
                last_modified="2026-07-18T08:00:00Z", version="99"
            ),
        }
    )
    return _encode_figma_cursor(
        team_id="team-1",
        since=since,
        team_acl_hash=_FIGMA_TEAM_HASH,
        projects={
            "proj-1": _FigmaProjectCursorEntry(acl_hash=proj_hash, files=file_map),
        },
    )


_FIGMA_ALICE = uuid.uuid4()
_FIGMA_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": _FIGMA_ALICE},
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)


class _FigmaHarness(ConnectorHarness):
    """Managed Figma connector harness over the real guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeFigmaConformance()) as http:
            yield ConnectorRun(http=http, acl_context=_FIGMA_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeFigmaConformance()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_FIGMA_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeFigmaConformance
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda _host: "104.18.32.7")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, _ip: url)
        spec = get_connector("figma").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="figma-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_FIGMA = _FigmaHarness(
    name="figma",
    valid_config={"team_id": "team-1", "project_ids": ["proj-1"], "include_comments": True},
    invalid_configs=(
        {},
        {"team_id": ""},
        {"team_id": "../evil"},
        {"team_id": "team-1", "project_ids": []},
        {"team_id": "team-1", "project_ids": "proj-1"},
        {"team_id": "team-1", "include_comments": "yes"},
        {"team_id": "team-1", "unknown_key": True},
    ),
    sync_fault_code="figma_api_error",
    changes_fault_code="figma_api_error",
    start_cursor=_figma_cursor(),
    expired_cursor="legacy-figma-cursor",
    fault_cursor=_figma_cursor(since="2021-01-01T00:00:00Z"),
    cascade_cursor=_figma_cursor(
        since="2026-07-18T10:30:00Z",
        proj_hash="stale-project-acl-hash",
        files={
            "file-conformance": _FigmaFileCursorEntry(
                last_modified="2026-07-18T10:30:00Z", version="102"
            )
        },
    ),
    cascade_scope_id="project:proj-1",
    incomplete_cursor=_figma_cursor(since="2022-01-01T00:00:00Z"),
    acl_context=_FIGMA_CTX,
    acl_cases=(
        AclCase(
            label="attested Figma project member maps to that user only",
            raw={
                "permissions": [
                    {
                        "type": "user",
                        "role": "editor",
                        "email": "alice@acme.test",
                        "origin": "direct",
                    },
                    {
                        "type": "user",
                        "role": "viewer",
                        "email": "bob@acme.test",
                        "origin": "direct",
                    },
                ],
                "direct_only": False,
            },
            source_allow=frozenset({f"user:{_FIGMA_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_FIGMA_ALICE}"}),
        ),
        AclCase(
            label="explicit link-public Figma file maps to tenant",
            raw={
                "permissions": [{"type": "anyone", "role": "viewer", "origin": "direct"}],
                "direct_only": False,
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="unexpanded Figma team grants nobody in v1",
            raw={
                "permissions": [
                    {"type": "team", "role": "viewer", "name": "Design", "origin": "inherited"}
                ],
                "direct_only": False,
            },
            source_allow=frozenset({f"user:{_FIGMA_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="Figma org-wide and domain shares grant nobody in v1",
            raw={
                "permissions": [
                    {"type": "org", "role": "viewer", "origin": "inherited"},
                    {
                        "type": "domain",
                        "role": "viewer",
                        "domain": "acme.test",
                        "origin": "inherited",
                    },
                ],
                "direct_only": False,
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
        AclCase(
            label="invite-only project drops inherited team member",
            raw={
                "permissions": [
                    {
                        "type": "user",
                        "role": "editor",
                        "email": "alice@acme.test",
                        "origin": "inherited",
                    }
                ],
                "direct_only": True,
            },
            source_allow=frozenset(),
            expected=frozenset(),
        ),
    ),
)


# --- bitbucket ---------------------------------------------------------------


class _FakeBitbucketConformance:
    """Minimal scriptable Bitbucket Cloud REST v2.0 double for SDK conformance checks."""

    def __init__(self) -> None:
        self.fail_all = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"error": {"message": "bitbucket is unwell"}})
        path = request.url.path
        if path == "/2.0/user":
            return httpx.Response(200, json={"account_id": "acc-admin", "email": "admin@acme.test"})
        if path == "/2.0/repositories/acme/app":
            return httpx.Response(
                200,
                json={
                    "full_name": "acme/app",
                    "slug": "app",
                    "is_private": True,
                    "mainbranch": {"type": "branch", "name": "main"},
                    "workspace": {"slug": "acme"},
                },
            )
        if path == "/2.0/repositories/acme/app/refs/branches/main":
            return httpx.Response(
                200,
                json={
                    "name": "main",
                    "target": {
                        "hash": "hash-2",
                        "date": "2026-07-20T10:00:00Z",
                    },
                },
            )
        if path == "/2.0/repositories/acme/app/permissions-config/users":
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "permission": "read",
                            "user": {"account_id": "acc-alice", "email": "alice@acme.test"},
                        }
                    ]
                },
            )
        if path == "/2.0/repositories/acme/app/permissions-config/groups":
            return httpx.Response(200, json={"values": []})
        if path == "/2.0/repositories/acme/app/src/hash-2/":
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "path": "README.md",
                            "type": "commit_file",
                            "size": 16,
                            "attributes": [],
                        }
                    ]
                },
            )
        if path == "/2.0/repositories/acme/app/src/hash-2/README.md":
            return httpx.Response(200, content=b"# Conformance\n")
        if path == "/2.0/repositories/acme/app/diffstat/hash-1..hash-2":
            return httpx.Response(
                200,
                json={
                    "values": [
                        {"status": "modified", "new": {"path": "README.md"}},
                        {"status": "removed", "old": {"path": "old.md"}},
                    ]
                },
            )
        if path == "/2.0/repositories/acme/app/diffstat/hash-expired..hash-2":
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        if path == "/2.0/repositories/acme/app/diffstat/hash-fault..hash-2":
            return httpx.Response(500, json={"error": {"message": "transient"}})
        if path == "/2.0/repositories/acme/app/diffstat/hash-incomplete..hash-2":
            return httpx.Response(200, json={"unexpected": "missing values"})
        if path == "/2.0/repositories/acme/app/pullrequests":
            return httpx.Response(200, json={"values": []})
        if path == "/2.0/repositories/acme/app/issues":
            return httpx.Response(200, json={"values": []})
        return httpx.Response(404, json={"error": {"message": f"unrouted: {path}"}})


_BITBUCKET_ACL_HASH = _hash_bitbucket_acl(
    {
        "is_private": True,
        "direct_only": False,
        "permissions": [
            {
                "email": "alice@acme.test",
                "inherited": False,
                "role": "read",
                "type": "user",
            }
        ],
    }
)


def _bitbucket_cursor(*, commit_hash: str, acl_hash: str = _BITBUCKET_ACL_HASH) -> str:
    return _encode_bitbucket_cursor(
        since="2026-07-20T00:00:00Z",
        repos={
            "acme/app": {
                "branch": "main",
                "hash": commit_hash,
                "acl_hash": acl_hash,
                "files": ["README.md", "old.md"],
                "prs": [],
                "issues": [],
            }
        },
    )


class _BitbucketHarness(ConnectorHarness):
    """Managed Bitbucket Cloud connector behind the REAL framework guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeBitbucketConformance()) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeBitbucketConformance()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeBitbucketConformance
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "104.192.141.1")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("bitbucket").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="bitbucket-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_BITBUCKET = _BitbucketHarness(
    name="bitbucket",
    valid_config={"repos": ["acme/app"]},
    invalid_configs=(
        {},
        {"repos": []},
        {"repos": "acme/app"},
        {"repos": ["not-a-slug"]},
        {"repos": ["acme/../evil"]},
        {"workspace": ""},
        {
            "repos": ["acme/app"],
            "include_code": False,
            "include_prs": False,
            "include_issues": False,
        },
    ),
    sync_fault_code="bitbucket_api_error",
    changes_fault_code="bitbucket_api_error",
    start_cursor=_bitbucket_cursor(commit_hash="hash-1"),
    expired_cursor=_bitbucket_cursor(commit_hash="hash-expired"),
    fault_cursor=_bitbucket_cursor(commit_hash="hash-fault"),
    cascade_cursor=_bitbucket_cursor(commit_hash="hash-2", acl_hash="stale-acl-hash"),
    cascade_scope_id="repo:acme/app",
    incomplete_cursor=_bitbucket_cursor(commit_hash="hash-incomplete"),
    acl_context=_GDRIVE_CTX,
    acl_cases=(
        AclCase(
            label="attested repo user maps to that user only",
            raw={
                "is_private": True,
                "permissions": [
                    {
                        "type": "user",
                        "role": "read",
                        "email": "alice@acme.test",
                        "inherited": False,
                    },
                    {
                        "type": "user",
                        "role": "read",
                        "email": "bob@acme.test",
                        "inherited": False,
                    },
                ],
            },
            source_allow=frozenset({f"user:{_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="public repo maps to the tenant principal",
            raw={"is_private": False, "permissions": [{"type": "anyone", "role": "read"}]},
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="private repo denies contradictory anyone wildcard",
            raw={"is_private": True, "permissions": [{"type": "anyone", "role": "read"}]},
            source_allow=frozenset(),
            expected=frozenset(),
        ),
        AclCase(
            label="unexpanded workspace group grants nobody",
            raw={
                "is_private": True,
                "permissions": [{"type": "group", "role": "read", "slug": "eng"}],
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="domain share grants nobody in v1",
            raw={
                "is_private": True,
                "permissions": [{"type": "domain", "role": "read", "domain": "acme.test"}],
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
        AclCase(
            label="expiring grant denies",
            raw={
                "is_private": True,
                "permissions": [
                    {
                        "type": "user",
                        "role": "read",
                        "email": "alice@acme.test",
                        "expires_at": "2030-01-01T00:00:00Z",
                    }
                ],
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
    ),
)


# --- sharepoint --------------------------------------------------------------

_SP_SITE_ID = (
    "contoso.sharepoint.com,"
    "11111111-1111-1111-1111-111111111111,"
    "22222222-2222-2222-2222-222222222222"
)
_SP_DRIVE_ID = "b!sp-conformance-drive"
_SP_FOLDER_ID = "folder-eng"


def _sharepoint_cursor(*, token: str) -> str:
    return json.dumps(
        {
            "v": 1,
            "sites": [_SP_SITE_ID],
            "drive_ids": [_SP_DRIVE_ID],
            "folder_ids": None,
            "folder_paths": None,
            "drives": {
                f"{_SP_SITE_ID}|{_SP_DRIVE_ID}": {
                    "delta_link": (
                        f"https://graph.microsoft.com/v1.0/drives/{_SP_DRIVE_ID}/root/delta"
                        f"?token={token}"
                    ),
                    "root_id": "root-1",
                    "drive_perm_hash": None,
                }
            },
        },
        separators=(",", ":"),
        sort_keys=True,
    )


class _FakeSharePointConformance:
    """Minimal offline Microsoft Graph SharePoint double for the SDK conformance kit."""

    def __init__(self) -> None:
        self.fail_all = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"error": {"code": "serviceNotAvailable"}})

        from urllib.parse import unquote

        path = unquote(request.url.path)
        params = request.url.params

        if path == "/v1.0/me":
            return self._json({"mail": "admin@acme.test"})

        if path == f"/v1.0/sites/{_SP_SITE_ID}":
            return self._json(
                {
                    "id": _SP_SITE_ID,
                    "displayName": "Engineering",
                    "webUrl": "https://contoso.sharepoint.com/sites/eng",
                }
            )

        if path == f"/v1.0/sites/{_SP_SITE_ID}/drives":
            return self._json(
                {
                    "value": [
                        {
                            "id": _SP_DRIVE_ID,
                            "name": "Documents",
                            "driveType": "documentLibrary",
                            "webUrl": "https://contoso.sharepoint.com/sites/eng/Documents",
                        }
                    ]
                }
            )

        file_item = {
            "id": "doc-1",
            "name": "Handbook.md",
            "file": {"mimeType": "text/markdown"},
            "size": 25,
            "lastModifiedDateTime": "2026-07-18T10:00:00Z",
            "parentReference": {
                "driveId": _SP_DRIVE_ID,
                "id": _SP_FOLDER_ID,
                "path": f"/drives/{_SP_DRIVE_ID}/root:/Engineering",
            },
            "webUrl": "https://contoso.sharepoint.com/sites/eng/Documents/Engineering/Handbook.md",
        }
        folder_item = {
            "id": _SP_FOLDER_ID,
            "name": "Engineering",
            "folder": {"childCount": 1},
            "parentReference": {
                "driveId": _SP_DRIVE_ID,
                "id": "root-1",
                "path": f"/drives/{_SP_DRIVE_ID}/root:",
            },
        }
        root_item = {
            "id": "root-1",
            "name": "root",
            "root": {},
            "folder": {"childCount": 1},
        }

        if path == f"/v1.0/drives/{_SP_DRIVE_ID}/root/delta":
            token = params.get("token")
            base_delta = f"https://graph.microsoft.com/v1.0/drives/{_SP_DRIVE_ID}/root/delta"
            if token == "expired-tok":
                return httpx.Response(410, json={"error": {"code": "resyncRequired"}})
            if token == "fault-tok":
                return httpx.Response(500, json={"error": {"code": "serviceNotAvailable"}})
            if token == "cascade-tok":
                return self._json(
                    {
                        "value": [folder_item],
                        "@odata.deltaLink": f"{base_delta}?token=after-cascade",
                    }
                )
            if token == "incomplete-tok":
                # Live delta entry with neither file nor folder facet -> INCOMPLETE
                return self._json(
                    {
                        "value": [{"id": "mystery-item"}],
                        "@odata.deltaLink": f"{base_delta}?token=after-incomplete",
                    }
                )
            if token == "start-tok":
                return self._json(
                    {
                        "value": [
                            file_item,
                            {"id": "doc-deleted", "@removed": {"reason": "deleted"}},
                        ],
                        "@odata.deltaLink": f"{base_delta}?token=steady-tok",
                    }
                )
            if token is not None:
                return self._json(
                    {"value": [], "@odata.deltaLink": f"{base_delta}?token={token}-next"}
                )
            return self._json(
                {
                    "value": [root_item, folder_item, file_item],
                    "@odata.deltaLink": f"{base_delta}?token=start-tok",
                }
            )

        if path == f"/v1.0/drives/{_SP_DRIVE_ID}/items/{_SP_FOLDER_ID}/children":
            return self._json({"value": [file_item]})

        if path in {
            f"/v1.0/drives/{_SP_DRIVE_ID}/items/doc-1/permissions",
            f"/v1.0/drives/{_SP_DRIVE_ID}/items/root-1/permissions",
        }:
            return self._json(
                {
                    "value": [
                        {
                            "id": "p-alice",
                            "roles": ["read"],
                            "grantedToV2": {"user": {"email": "alice@acme.test"}},
                        }
                    ]
                }
            )

        if path == f"/v1.0/drives/{_SP_DRIVE_ID}/items/doc-1/content":
            body = b"# SharePoint Handbook\nHi."
            return httpx.Response(
                200,
                content=body,
                headers={"Content-Length": str(len(body))},
            )

        return httpx.Response(404, json={"error": {"code": "notFound"}})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


class _SharePointHarness(ConnectorHarness):
    """Managed SharePoint Online harness behind the real guarded OAuth client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeSharePointConformance()) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeSharePointConformance()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeSharePointConformance
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda _host: "20.190.159.0")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, _ip: url)
        spec = get_connector("sharepoint").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="sharepoint-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_SHAREPOINT = _SharePointHarness(
    name="sharepoint",
    valid_config={
        "site_ids": [_SP_SITE_ID],
        "drive_ids": [_SP_DRIVE_ID],
    },
    invalid_configs=(
        {},
        {"site_ids": []},
        {"site_ids": ["../etc/passwd"]},
        {"site_ids": ["https://evil.test/site"]},
        {"site_ids": [_SP_SITE_ID], "drive_ids": []},
        {"site_ids": [_SP_SITE_ID], "folder_paths": ["/Eng/../Secret"]},
        {"site_ids": [_SP_SITE_ID], "site_url": "http://169.254.169.254"},
    ),
    sync_fault_code="sharepoint_api_error",
    changes_fault_code="sharepoint_api_error",
    start_cursor=_sharepoint_cursor(token="start-tok"),
    expired_cursor=_sharepoint_cursor(token="expired-tok"),
    fault_cursor=_sharepoint_cursor(token="fault-tok"),
    cascade_cursor=_sharepoint_cursor(token="cascade-tok"),
    cascade_scope_id=f"folder:{_SP_DRIVE_ID}:{_SP_FOLDER_ID}",
    incomplete_cursor=_sharepoint_cursor(token="incomplete-tok"),
    acl_context=_GDRIVE_CTX,
    acl_cases=(
        AclCase(
            label="attested SharePoint user permission maps to that user only",
            raw={
                "permissions": [
                    {
                        "roles": ["read"],
                        "grantedToV2": {"user": {"email": "alice@acme.test"}},
                    },
                    {
                        "roles": ["read"],
                        "grantedToV2": {"user": {"email": "unattested@acme.test"}},
                    },
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}", "user:<unattested>"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="unguarded anonymous sharing link maps to tenant principal",
            raw={
                "permissions": [{"roles": ["read"], "link": {"scope": "anonymous", "type": "view"}}]
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="broken inheritance excludes inheritedFrom site/library permissions",
            raw={
                "has_unique_permissions": True,
                "permissions": [
                    {
                        "roles": ["owner"],
                        "grantedToV2": {"user": {"email": "alice@acme.test"}},
                    },
                    {
                        "roles": ["read"],
                        "inheritedFrom": {"driveId": _SP_DRIVE_ID, "id": "root-1"},
                        "grantedToV2": {"user": {"email": "bob@acme.test"}},
                    },
                ],
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="organization link fails closed in v1",
            raw={
                "permissions": [
                    {"roles": ["read"], "link": {"scope": "organization", "type": "view"}}
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="SharePoint siteGroup fails closed in v1",
            raw={
                "permissions": [
                    {
                        "roles": ["read"],
                        "grantedToV2": {"siteGroup": {"id": "5", "displayName": "Site Members"}},
                    }
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="expiring grant denies",
            raw={
                "permissions": [
                    {
                        "roles": ["read"],
                        "expirationDateTime": "2030-01-01T00:00:00Z",
                        "grantedToV2": {"user": {"email": "alice@acme.test"}},
                    }
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
    ),
)


# --- outlook -----------------------------------------------------------------

_OUTLOOK_ALICE = uuid.uuid4()
_OUTLOOK_BOB = uuid.uuid4()
_OUTLOOK_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _OUTLOOK_ALICE,
        "bob@acme.test": _OUTLOOK_BOB,
    },
    evaluated_at=datetime(2026, 7, 18, tzinfo=UTC),
)


def _outlook_cursor(mail_token: str, cal_token: str = "cal-1") -> str:
    return json.dumps(
        {
            "v": 1,
            "mailbox": "alice@acme.test",
            "mail_deltas": {
                "inbox": f"https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken={mail_token}"
            },
            "calendar_deltas": {
                "cal-primary": f"https://graph.microsoft.com/v1.0/me/calendars/cal-primary/calendarView/delta?$deltatoken={cal_token}"
            },
        },
        separators=(",", ":"),
        sort_keys=True,
    )


class _FakeOutlookConformance:
    """Offline Microsoft Graph v1.0 Outlook Mail & Calendar fake for conformance."""

    def __init__(self) -> None:
        self.fail_all = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"error": {"code": "InternalServerError"}})
        path = request.url.path
        query = str(request.url.query.decode("utf-8")) if request.url.query else ""

        if path == "/v1.0/me":
            return httpx.Response(
                200,
                json={"mail": "alice@acme.test", "userPrincipalName": "alice@acme.test"},
            )
        if path == "/v1.0/me/mailFolders":
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "inbox",
                            "displayName": "Inbox",
                            "totalItemCount": 1,
                            "unreadItemCount": 0,
                        }
                    ]
                },
            )
        if path == "/v1.0/me/mailFolders/inbox/messages/delta":
            if "deltatoken=expired" in query:
                return httpx.Response(
                    410,
                    json={"error": {"code": "syncStateNotFound", "message": "expired"}},
                )
            if "deltatoken=fault" in query:
                return httpx.Response(503, json={"error": {"code": "ServiceUnavailable"}})
            if "deltatoken=cascade" in query:
                return httpx.Response(
                    200,
                    json={
                        "value": [
                            {
                                "id": "msg-deleted",
                                "@removed": {"reason": "deleted"},
                            }
                        ],
                        "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=cascade-next",
                    },
                )
            if "deltatoken=incomplete" in query:
                return httpx.Response(
                    200,
                    json={
                        "value": [
                            {"subject": "malformed-missing-id"},
                        ],
                        "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=incomplete-next",
                    },
                )
            if "deltatoken=next" in query:
                return httpx.Response(
                    200,
                    json={
                        "value": [],
                        "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=next",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "msg-1",
                            "conversationId": "conv-1",
                            "subject": "Q4 Launch Plan",
                            "from": {
                                "emailAddress": {
                                    "name": "Alice",
                                    "address": "alice@acme.test",
                                }
                            },
                            "toRecipients": [
                                {
                                    "emailAddress": {
                                        "name": "Bob",
                                        "address": "bob@acme.test",
                                    }
                                }
                            ],
                            "receivedDateTime": "2026-07-18T10:00:00Z",
                            "lastModifiedDateTime": "2026-07-18T10:00:00Z",
                            "body": {
                                "contentType": "html",
                                "content": "<p>Launch checklist is ready.</p>",
                            },
                            "bodyPreview": "Launch checklist is ready.",
                            "hasAttachments": False,
                            "parentFolderId": "inbox",
                            "webLink": "https://outlook.office.com/mail/id/msg-1",
                        }
                    ],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=next",
                },
            )
        if path == "/v1.0/me/calendars":
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "cal-primary",
                            "name": "Calendar",
                            "isDefaultCalendar": True,
                        }
                    ]
                },
            )
        if path == "/v1.0/me/calendars/cal-primary/calendarView/delta":
            if "deltatoken=cal-next" in query:
                return httpx.Response(
                    200,
                    json={
                        "value": [],
                        "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/calendars/cal-primary/calendarView/delta?$deltatoken=cal-next",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "evt-1",
                            "subject": "Architecture Review",
                            "start": {"dateTime": "2026-07-18T14:00:00", "timeZone": "UTC"},
                            "end": {"dateTime": "2026-07-18T15:00:00", "timeZone": "UTC"},
                            "location": {"displayName": "Room 4B"},
                            "organizer": {
                                "emailAddress": {"name": "Alice", "address": "alice@acme.test"}
                            },
                            "attendees": [],
                            "isAllDay": False,
                            "isCancelled": False,
                            "sensitivity": "normal",
                            "bodyPreview": "Review Q4 architecture.",
                            "lastModifiedDateTime": "2026-07-18T09:00:00Z",
                            "webLink": "https://outlook.office.com/calendar/item/evt-1",
                        }
                    ],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/calendars/cal-primary/calendarView/delta?$deltatoken=cal-next",
                },
            )
        return httpx.Response(404, json={"error": {"code": "ResourceNotFound"}})


class _OutlookHarness(ConnectorHarness):
    """Managed Outlook Mail & Calendar connector harness over the real guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeOutlookConformance()) as http:
            yield ConnectorRun(http=http, acl_context=_OUTLOOK_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeOutlookConformance()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_OUTLOOK_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeOutlookConformance
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "20.190.159.0")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("outlook").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="outlook-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_OUTLOOK = _OutlookHarness(
    name="outlook",
    valid_config={
        "include_mail": True,
        "include_calendar": True,
        "folder_ids": ["inbox"],
        "calendar_ids": ["cal-primary"],
        "timezone": "UTC",
    },
    invalid_configs=(
        {"unknown_key": "nope"},
        {"include_mail": False, "include_calendar": False},
        {"include_mail": "yes"},
        {"folder_ids": "inbox"},
        {"folder_ids": ["inbox/../admin"]},
        {"folder_ids": ["inbox"], "exclude_folder_ids": ["inbox"]},
        {"timezone": "UTC\r\nX-Injected: 1"},
        {"calendar_window_past_days": 0},
        {"max_messages": True},
    ),
    sync_fault_code="outlook_api_error",
    changes_fault_code="outlook_api_error",
    start_cursor=_outlook_cursor("start", "cal-1"),
    expired_cursor=_outlook_cursor("expired", "cal-1"),
    fault_cursor=_outlook_cursor("fault", "cal-1"),
    cascade_cursor=_outlook_cursor("cascade", "cal-1"),
    cascade_scope_id="folder:inbox",
    incomplete_cursor=_outlook_cursor("incomplete", "cal-1"),
    acl_context=_OUTLOOK_CTX,
    acl_cases=(
        AclCase(
            label="attested delegated owner maps exclusively to owner principal",
            raw={
                "grants": [
                    {
                        "type": "owner",
                        "role": "owner",
                        "email": "alice@acme.test",
                        "origin": "direct",
                    },
                    {
                        "type": "owner",
                        "role": "owner",
                        "email": "unattested@acme.test",
                        "origin": "direct",
                    },
                ],
                "direct_only": True,
            },
            source_allow=frozenset({f"user:{_OUTLOOK_ALICE}", "user:<unattested>"}),
            expected=frozenset({f"user:{_OUTLOOK_ALICE}"}),
        ),
        AclCase(
            label="mailbox delegate fails closed in v1",
            raw={
                "grants": [
                    {
                        "type": "delegate",
                        "role": "reader",
                        "email": "bob@acme.test",
                        "origin": "direct",
                    }
                ],
                "direct_only": True,
            },
            source_allow=frozenset({f"user:{_OUTLOOK_BOB}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="private sensitivity denies inherited and anyone grants",
            raw={
                "grants": [
                    {
                        "type": "owner",
                        "role": "owner",
                        "email": "alice@acme.test",
                        "origin": "direct",
                    },
                    {
                        "type": "user",
                        "role": "reader",
                        "email": "bob@acme.test",
                        "origin": "inherited",
                    },
                    {
                        "type": "anyone",
                        "role": "reader",
                        "origin": "direct",
                    },
                ],
                "direct_only": False,
                "sensitivity": "private",
            },
            source_allow=frozenset({f"user:{_OUTLOOK_ALICE}"}),
            expected=frozenset({f"user:{_OUTLOOK_ALICE}"}),
        ),
    ),
)


# --- onedrive ----------------------------------------------------------------


class _FakeOneDrive:
    """Minimal scriptable Microsoft Graph OneDrive double for SDK conformance."""

    def __init__(self) -> None:
        self.fail_all = False
        self.drive_id = "b!drive-conformance"
        self.items: dict[str, dict[str, Any]] = {
            "folder-eng": {
                "id": "folder-eng",
                "name": "Engineering",
                "folder": {"childCount": 2},
                "parentReference": {
                    "driveId": self.drive_id,
                    "id": "root-id",
                    "path": "/drive/root:",
                },
                "webUrl": "https://contoso-my.sharepoint.com/personal/alice/Documents/Engineering",
            },
            "file-spec": {
                "id": "file-spec",
                "name": "Spec.md",
                "size": 32,
                "file": {"mimeType": "text/markdown"},
                "lastModifiedDateTime": "2026-07-18T10:00:00Z",
                "parentReference": {
                    "driveId": self.drive_id,
                    "id": "folder-eng",
                    "path": "/drive/root:/Engineering",
                },
                "webUrl": "https://contoso-my.sharepoint.com/personal/alice/Documents/Engineering/Spec.md",
            },
            "file-guide": {
                "id": "file-guide",
                "name": "Guide.html",
                "size": 48,
                "file": {"mimeType": "text/html"},
                "lastModifiedDateTime": "2026-07-18T10:05:00Z",
                "parentReference": {
                    "driveId": self.drive_id,
                    "id": "folder-eng",
                    "path": "/drive/root:/Engineering",
                },
                "webUrl": "https://contoso-my.sharepoint.com/personal/alice/Documents/Engineering/Guide.html",
            },
        }
        self.permissions: dict[str, list[dict[str, Any]]] = {
            "file-spec": [
                {
                    "id": "perm-alice",
                    "roles": ["read"],
                    "grantedToV2": {"user": {"email": "alice@acme.test"}},
                }
            ],
            "file-guide": [
                {
                    "id": "perm-alice-2",
                    "roles": ["write"],
                    "grantedToV2": {"user": {"email": "alice@acme.test"}},
                }
            ],
        }
        self.contents: dict[str, bytes] = {
            "file-spec": b"# OneDrive Spec\nDetails here.",
            "file-guide": b"<html><body><h1>Guide</h1><p>OneDrive HTML doc.</p></body></html>",
        }

    def delta_url(self, token: str) -> str:
        return f"https://graph.microsoft.com/v1.0/drives/{self.drive_id}/root/delta?token={token}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_all:
            return httpx.Response(500, json={"error": {"code": "generalException"}})
        path = request.url.path
        params = request.url.params
        if path == "/v1.0/me":
            return self._json({"mail": "admin@acme.test", "userPrincipalName": "admin@acme.test"})
        if path == "/v1.0/me/drive" or path == f"/v1.0/drives/{self.drive_id}":
            return self._json({"id": self.drive_id, "driveType": "business"})
        if path == f"/v1.0/drives/{self.drive_id}/root/delta":
            token = params.get("token", "")
            if token == "latest":
                return self._json({"value": [], "@odata.deltaLink": self.delta_url("baseline-0")})
            if token == "expired-tok":
                return httpx.Response(
                    410, json={"error": {"code": "resyncRequired", "message": "Token expired"}}
                )
            if token == "fault-tok":
                return httpx.Response(500, json={"error": {"code": "generalException"}})
            if token == "cursor-1":
                return self._json(
                    {
                        "value": [
                            self.items["file-spec"],
                            {"id": "file-old", "@removed": {"reason": "deleted"}},
                        ],
                        "@odata.deltaLink": self.delta_url("cursor-2"),
                    }
                )
            if token == "cascade-tok":
                return self._json(
                    {
                        "value": [self.items["folder-eng"]],
                        "@odata.deltaLink": self.delta_url("cascade-next"),
                    }
                )
            if token == "incomplete-tok":
                return self._json(
                    {
                        "value": [{"id": "item-missing-facets"}],
                        "@odata.deltaLink": self.delta_url("incomplete-next"),
                    }
                )
            return self._json({"value": [], "@odata.deltaLink": self.delta_url(f"{token}-next")})
        if path == f"/v1.0/drives/{self.drive_id}/root/children":
            return self._json({"value": [self.items["folder-eng"]]})
        if path.endswith("/children"):
            folder_id = path.split("/items/")[1].split("/")[0]
            children = [
                item
                for item in self.items.values()
                if item.get("parentReference", {}).get("id") == folder_id
            ]
            return self._json({"value": children})
        if path.endswith("/permissions"):
            item_id = path.split("/items/")[1].split("/")[0]
            return self._json({"value": self.permissions.get(item_id, [])})
        if path.endswith("/content"):
            item_id = path.split("/items/")[1].split("/")[0]
            return httpx.Response(200, content=self.contents.get(item_id, b""))
        if "/items/" in path:
            item_id = path.rsplit("/items/", 1)[1]
            entry = self.items.get(item_id)
            if entry is None:
                return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
            return self._json(dict(entry))
        return httpx.Response(404, json={"error": {"code": "itemNotFound"}})  # pragma: no cover

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


class _OneDriveHarness(ConnectorHarness):
    """Managed Microsoft OneDrive connector harness over the real guarded client."""

    @asynccontextmanager
    async def run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        async with self._client(monkeypatch, _FakeOneDrive()) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def faulting_run(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
        fake = _FakeOneDrive()
        fake.fail_all = True
        async with self._client(monkeypatch, fake) as http:
            yield ConnectorRun(http=http, acl_context=_GDRIVE_CTX)

    @asynccontextmanager
    async def _client(
        self, monkeypatch: pytest.MonkeyPatch, fake: _FakeOneDrive
    ) -> AsyncIterator[httpx.AsyncClient]:
        from app.connectors.oauth import build_authenticated_client
        from app.connectors.registry import get_connector

        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "20.190.159.0")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
        spec = get_connector("onedrive").oauth_spec()  # type: ignore[attr-defined]
        client = build_authenticated_client(
            spec,
            access_token="onedrive-conformance-token",
            timeout=5.0,
            inner_transport=httpx.MockTransport(fake.handler),
        )
        try:
            yield client
        finally:
            await client.aclose()


_ONEDRIVE_DRIVE_ID = "b!drive-conformance"
_ONEDRIVE_DELTA_BASE = f"https://graph.microsoft.com/v1.0/drives/{_ONEDRIVE_DRIVE_ID}/root/delta"

_ONEDRIVE = _OneDriveHarness(
    name="onedrive",
    valid_config={
        "mode": "selected",
        "drive_id": _ONEDRIVE_DRIVE_ID,
        "folder_ids": ["folder-eng"],
    },
    invalid_configs=(
        {},
        {"mode": "unknown"},
        {"mode": "my_drive", "folder_ids": ["folder-eng"]},
        {"mode": "selected"},
        {"mode": "drive"},
        {"mode": "selected", "folder_ids": "folder-eng"},
        {"mode": "selected", "folder_ids": ["../escape"]},
        {"mode": "selected", "folder_paths": ["Engineering"]},
        {"mode": "selected", "folder_paths": ["/Engineering/../Secret"]},
        {"mode": "selected", "folder_ids": ["folder-eng"], "include_subfolders": "yes"},
        {"mode": "selected", "folder_ids": ["folder-eng"], "unknown_option": True},
    ),
    sync_fault_code="onedrive_api_error",
    changes_fault_code="onedrive_api_error",
    start_cursor=_encode_onedrive_cursor(
        drive_id=_ONEDRIVE_DRIVE_ID,
        delta_link=f"{_ONEDRIVE_DELTA_BASE}?token=cursor-1",
        selected_folder_ids=("folder-eng",),
    ),
    expired_cursor=_encode_onedrive_cursor(
        drive_id=_ONEDRIVE_DRIVE_ID,
        delta_link=f"{_ONEDRIVE_DELTA_BASE}?token=expired-tok",
        selected_folder_ids=("folder-eng",),
    ),
    fault_cursor=_encode_onedrive_cursor(
        drive_id=_ONEDRIVE_DRIVE_ID,
        delta_link=f"{_ONEDRIVE_DELTA_BASE}?token=fault-tok",
        selected_folder_ids=("folder-eng",),
    ),
    cascade_cursor=_encode_onedrive_cursor(
        drive_id=_ONEDRIVE_DRIVE_ID,
        delta_link=f"{_ONEDRIVE_DELTA_BASE}?token=cascade-tok",
        selected_folder_ids=("folder-eng",),
    ),
    cascade_scope_id=f"folder:{_ONEDRIVE_DRIVE_ID}:folder-eng",
    incomplete_cursor=_encode_onedrive_cursor(
        drive_id=_ONEDRIVE_DRIVE_ID,
        delta_link=f"{_ONEDRIVE_DELTA_BASE}?token=incomplete-tok",
        selected_folder_ids=("folder-eng",),
    ),
    acl_context=_GDRIVE_CTX,
    acl_cases=(
        AclCase(
            label="attested user maps to that user only",
            raw={
                "permissions": [
                    {
                        "roles": ["read"],
                        "grantedToV2": {"user": {"email": "alice@acme.test"}},
                    },
                    {
                        "roles": ["read"],
                        "grantedToV2": {"user": {"email": "bob@acme.test"}},
                    },
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}", "user:<bob-unattested>"}),
            expected=frozenset({f"user:{_ALICE}"}),
        ),
        AclCase(
            label="anonymous public link maps to tenant principal",
            raw={
                "permissions": [{"roles": ["read"], "link": {"type": "view", "scope": "anonymous"}}]
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset({"tenant"}),
        ),
        AclCase(
            label="organization-scoped link fails closed in v1 (domain equivalent)",
            raw={
                "permissions": [
                    {"roles": ["read"], "link": {"type": "view", "scope": "organization"}}
                ]
            },
            source_allow=frozenset({"tenant"}),
            expected=frozenset(),
        ),
        AclCase(
            label="expiring grant denies (key presence)",
            raw={
                "permissions": [
                    {
                        "roles": ["read"],
                        "grantedToV2": {"user": {"email": "alice@acme.test"}},
                        "expirationDateTime": "2099-01-01T00:00:00Z",
                    }
                ]
            },
            source_allow=frozenset({f"user:{_ALICE}"}),
            expected=frozenset(),
        ),
        AclCase(
            label="inherited entry ignored under inheritedPermissionsDisabled",
            raw={
                "inheritedPermissionsDisabled": True,
                "permissions": [
                    {
                        "roles": ["read"],
                        "grantedToV2": {"user": {"email": "alice@acme.test"}},
                        "inheritedFrom": {"driveId": "d1", "id": "f1"},
                    }
                ],
            },
            source_allow=frozenset(),
            expected=frozenset(),
        ),
    ),
)


_HARNESSES: dict[str, ConnectorHarness] = {
    _WEB.name: _WEB,
    _GDRIVE.name: _GDRIVE,
    _CONFLUENCE.name: _CONFLUENCE,
    _NOTION.name: _NOTION,
    _JIRA.name: _JIRA,
    _GITHUB.name: _GITHUB,
    _SLACK.name: _SLACK,
    _LINEAR.name: _LINEAR,
    _GMAIL.name: _GMAIL,
    _MSTEAMS.name: _MSTEAMS,
    _ONEDRIVE.name: _ONEDRIVE,
    _OUTLOOK.name: _OUTLOOK,
    _S3_BUCKET.name: _S3_BUCKET,
    _GCAL.name: _GCAL,
    _SALESFORCE.name: _SALESFORCE,
    _GITLAB.name: _GITLAB,
    _ZENDESK.name: _ZENDESK,
    _HUBSPOT.name: _HUBSPOT,
    _DROPBOX.name: _DROPBOX,
    _BOX.name: _BOX,
    _ASANA.name: _ASANA,
    _SERVICENOW.name: _SERVICENOW,
    _INTERCOM.name: _INTERCOM,
    _FIGMA.name: _FIGMA,
    _BITBUCKET.name: _BITBUCKET,
    _SHAREPOINT.name: _SHAREPOINT,
}


def harness_names() -> frozenset[str]:
    """Connector names with a conformance harness."""
    return frozenset(_HARNESSES)


def harness_for(name: str) -> ConnectorHarness:
    """The harness for ``name``, or an actionable failure.

    The message is the onboarding instruction for the next connector author: the
    kit is parametrized over the *real* registry, so dropping a connector in
    without a harness is caught the moment the suite runs.
    """
    harness = _HARNESSES.get(name)
    assert harness is not None, (
        f"connector {name!r} is registered but has no conformance harness — add one in "
        "backend/tests/conformance/harnesses.py (an offline source + ConnectorRun, the "
        "invalid configs it must reject, and a fixture per declared capability). See "
        "docs/guides/building-a-connector.md."
    )
    return harness
