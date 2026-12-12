"""Unit, negative-security (INV-1/INV-2/INV-4/INV-8), and delta-sync tests for SharePoint Online.

Issue #956, ADR-0019 §2/§3/§4/§5. Exercises the real :class:`SharePointConnector`
behind the framework's real :func:`build_authenticated_client` egress guard
against an offline Microsoft Graph v1.0 test double (:class:`FakeSharePoint`).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

import httpx
import pytest

import app.net.egress as net_egress
from app.connectors.base import (
    AclMappingContext,
    ConnectorConfigError,
    ConnectorError,
    ConnectorRun,
    CursorExpiredError,
    FullSyncResult,
    PageIntegrity,
    SyncPage,
    get_fetch_changes,
    get_map_acl,
    get_oauth_spec,
)
from app.connectors.oauth import EgressNotAllowedError, build_authenticated_client
from app.connectors.registry import get_connector, registered_types
from app.connectors.sharepoint import CONNECTOR, SharePointConnector
from app.connectors.sharepoint.api import GRAPH_API_BASE, validate_graph_url
from app.connectors.sharepoint.connector import _CASCADE_REFETCH_BUDGET
from app.domain.entities import Source, SourceStatus

ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
CAROL_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
GROUP_ENG_ID = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": ALICE_ID,
        "bob@acme.test": BOB_ID,
    },
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)

SITE_1 = (
    "contoso.sharepoint.com,"
    "11111111-1111-1111-1111-111111111111,"
    "22222222-2222-2222-2222-222222222222"
)
DRIVE_DOCS = "b!docs-lib-1"
DRIVE_LEGAL = "b!legal-lib-2"


def user_perm(
    email: str,
    *,
    roles: list[str] | None = None,
    inherited_from: dict[str, str] | None = None,
    perm_id: str | None = None,
    **extra: object,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": perm_id or f"perm-{email}",
        "roles": ["read"] if roles is None else list(roles),
        "grantedToV2": {"user": {"email": email, "displayName": email.split("@", 1)[0]}},
        **extra,
    }
    if inherited_from is not None:
        entry["inheritedFrom"] = dict(inherited_from)
    return entry


def _source(
    *,
    site_ids: list[str] | None = None,
    drive_ids: list[str] | None = None,
    folder_ids: list[str] | None = None,
    folder_paths: list[str] | None = None,
) -> Source:
    cfg: dict[str, object] = {"site_ids": [SITE_1] if site_ids is None else list(site_ids)}
    if drive_ids is not None:
        cfg["drive_ids"] = list(drive_ids)
    if folder_ids is not None:
        cfg["folder_ids"] = list(folder_ids)
    if folder_paths is not None:
        cfg["folder_paths"] = list(folder_paths)
    now = datetime(2026, 7, 18, tzinfo=UTC)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=ALICE_ID,
        type="sharepoint",
        config=SharePointConnector.validate_config(cfg),
        status=SourceStatus.READY,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


class FakeSharePoint:
    """Offline Microsoft Graph v1.0 SharePoint double for unit & probe tests."""

    def __init__(self) -> None:
        self.me_email: str | None = "admin@acme.test"
        self.fail_all = False
        self.fail_status = 500
        self.rate_limit_once: set[str] = set()
        self.sites: dict[str, dict[str, Any]] = {}
        self.site_pages: list[list[dict[str, Any]]] | None = None
        self.drives: dict[str, list[dict[str, Any]]] = {}  # site_id -> list[drive]
        self.drive_pages: dict[str, list[list[dict[str, Any]]]] = {}
        self.delta_pages: dict[str, list[list[dict[str, Any]]]] = {}  # drive_id -> pages
        self.delta_tokens: dict[str, tuple[list[dict[str, Any]], str | None, str | None]] = {}
        self.expired_tokens: set[str] = set()
        self.expired_400_tokens: set[str] = set()
        self.fault_tokens: set[str] = set()
        self.items: dict[tuple[str, str], dict[str, Any]] = {}  # (drive_id, item_id) -> item
        self.children: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.permissions: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.contents: dict[tuple[str, str], bytes] = {}
        self.fail_permissions_for: set[tuple[str, str]] = set()
        self.fail_children_for: set[tuple[str, str]] = set()
        self.inject_off_host_next_link: str | None = None
        self.requests: list[httpx.Request] = []

    def add_site(
        self,
        site_id: str,
        *,
        display_name: str = "Engineering Site",
        web_url: str = "https://contoso.sharepoint.com/sites/eng",
    ) -> None:
        self.sites[site_id] = {
            "id": site_id,
            "displayName": display_name,
            "webUrl": web_url,
        }
        self.drives.setdefault(site_id, [])

    def add_drive(
        self,
        site_id: str,
        drive_id: str,
        *,
        name: str = "Documents",
        drive_type: str = "documentLibrary",
        root_id: str = "root-1",
        root_permissions: list[dict[str, Any]] | None = None,
    ) -> None:
        self.drives.setdefault(site_id, []).append(
            {
                "id": drive_id,
                "name": name,
                "driveType": drive_type,
                "webUrl": f"https://contoso.sharepoint.com/sites/eng/{name}",
            }
        )
        root_item = {
            "id": root_id,
            "name": "root",
            "root": {},
            "folder": {"childCount": 0},
        }
        self.items[(drive_id, root_id)] = root_item
        self.children.setdefault((drive_id, root_id), [])
        self.children.setdefault((drive_id, "root"), [])
        perms = (
            list(root_permissions)
            if root_permissions is not None
            else [user_perm("alice@acme.test", roles=["owner"])]
        )
        self.permissions[(drive_id, root_id)] = perms
        self.permissions[(drive_id, "root")] = perms
        self.delta_pages.setdefault(drive_id, [[root_item]])

    def add_folder(
        self,
        drive_id: str,
        folder_id: str,
        *,
        name: str,
        parent_id: str = "root-1",
        parent_path: str = "/drives/b!docs-lib-1/root:",
        permissions: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        folder: dict[str, Any] = {
            "id": folder_id,
            "name": name,
            "folder": {"childCount": 0},
            "parentReference": {"driveId": drive_id, "id": parent_id, "path": parent_path},
            "webUrl": f"https://contoso.sharepoint.com/sites/eng/Documents/{name}",
        }
        self.items[(drive_id, folder_id)] = folder
        self.children.setdefault((drive_id, folder_id), [])
        self.children.setdefault((drive_id, parent_id), []).append(folder)
        if parent_id == "root-1":
            self.children.setdefault((drive_id, "root"), []).append(folder)
        if permissions is not None:
            self.permissions[(drive_id, folder_id)] = list(permissions)
        self.delta_pages.setdefault(drive_id, [[]])[-1].append(folder)
        return folder

    def add_file(
        self,
        drive_id: str,
        item_id: str,
        *,
        name: str,
        content: bytes,
        mime_type: str = "text/plain",
        parent_id: str = "root-1",
        parent_path: str = "/drives/b!docs-lib-1/root:",
        permissions: list[dict[str, Any]] | None = None,
        has_unique_permissions: bool = False,
        modified_at: str = "2026-07-18T10:00:00Z",
        declared_size: int | None = None,
        add_to_initial_delta: bool = True,
    ) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": item_id,
            "name": name,
            "file": {"mimeType": mime_type},
            "size": len(content) if declared_size is None else declared_size,
            "lastModifiedDateTime": modified_at,
            "parentReference": {"driveId": drive_id, "id": parent_id, "path": parent_path},
            "webUrl": f"https://contoso.sharepoint.com/sites/eng/Documents/{name}",
        }
        if has_unique_permissions:
            item["hasUniquePermissions"] = True
        self.items[(drive_id, item_id)] = item
        self.contents[(drive_id, item_id)] = content
        self.permissions[(drive_id, item_id)] = (
            list(permissions)
            if permissions is not None
            else [
                user_perm(
                    "alice@acme.test",
                    roles=["read"],
                    inherited_from={"driveId": drive_id, "id": parent_id},
                )
            ]
        )
        self.children.setdefault((drive_id, parent_id), []).append(item)
        if parent_id == "root-1":
            self.children.setdefault((drive_id, "root"), []).append(item)
        if add_to_initial_delta:
            self.delta_pages.setdefault(drive_id, [[]])[-1].append(item)
        return item

    @staticmethod
    def delta_url(drive_id: str, token: str) -> str:
        return f"{GRAPH_API_BASE}/drives/{drive_id}/root/delta?token={token}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_all:
            return httpx.Response(self.fail_status, json={"error": {"code": "generalException"}})

        path = unquote(request.url.path)
        params = request.url.params

        if path in self.rate_limit_once:
            self.rate_limit_once.remove(path)
            return httpx.Response(429, headers={"Retry-After": "0"})

        if path == "/v1.0/me":
            return self._json({"mail": self.me_email})

        # Browse sites
        if path == "/v1.0/sites":
            if self.site_pages is not None:
                page_idx = int(params.get("page", "0"))
                batch = self.site_pages[page_idx]
                payload: dict[str, Any] = {"value": batch}
                if page_idx + 1 < len(self.site_pages):
                    payload["@odata.nextLink"] = (
                        self.inject_off_host_next_link
                        or f"{GRAPH_API_BASE}/sites?page={page_idx + 1}"
                    )
                return self._json(payload)
            return self._json({"value": list(self.sites.values())})

        # Site routes: /v1.0/sites/{site_id}[/drives]
        if path.startswith("/v1.0/sites/"):
            rest = path[len("/v1.0/sites/") :]
            if rest.endswith("/drives"):
                site_id = rest[: -len("/drives")]
                if site_id in self.drive_pages:
                    page_idx = int(params.get("page", "0"))
                    pages = self.drive_pages[site_id]
                    payload = {"value": pages[page_idx]}
                    if page_idx + 1 < len(pages):
                        payload["@odata.nextLink"] = (
                            self.inject_off_host_next_link
                            or f"{GRAPH_API_BASE}/sites/{site_id}/drives?page={page_idx + 1}"
                        )
                    return self._json(payload)
                return self._json({"value": self.drives.get(site_id, [])})
            site = self.sites.get(rest)
            if site is None:
                return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
            return self._json(site)

        # Drive routes: /v1.0/drives/{drive_id}/...
        if path.startswith("/v1.0/drives/"):
            rest = path[len("/v1.0/drives/") :]
            parts = rest.split("/")
            drive_id = parts[0]
            tail = parts[1:]

            # /root/delta
            if tail == ["root", "delta"]:
                token = params.get("token")
                if token is not None:
                    if token in self.expired_tokens:
                        return httpx.Response(410, json={"error": {"code": "resyncRequired"}})
                    if token in self.expired_400_tokens:
                        return httpx.Response(400, json={"error": {"code": "syncStateNotFound"}})
                    if token in self.fault_tokens:
                        return httpx.Response(500, json={"error": {"code": "serviceNotAvailable"}})
                    if token in self.delta_tokens:
                        items, next_tok, delta_tok = self.delta_tokens[token]
                        body: dict[str, Any] = {"value": items}
                        if next_tok is not None:
                            body["@odata.nextLink"] = self.delta_url(drive_id, next_tok)
                        if delta_tok is not None:
                            body["@odata.deltaLink"] = self.delta_url(drive_id, delta_tok)
                        return self._json(body)
                    # Steady-state replay on emitted terminal token
                    return self._json(
                        {"value": [], "@odata.deltaLink": self.delta_url(drive_id, f"{token}-next")}
                    )

                # Initial delta enumeration
                page_idx = int(params.get("page", "0"))
                pages = self.delta_pages.get(drive_id, [[]])
                body = {"value": pages[page_idx]}
                if page_idx + 1 < len(pages):
                    body["@odata.nextLink"] = (
                        self.inject_off_host_next_link
                        or f"{GRAPH_API_BASE}/drives/{drive_id}/root/delta?page={page_idx + 1}"
                    )
                else:
                    body["@odata.deltaLink"] = self.delta_url(drive_id, f"base-{drive_id}")
                return self._json(body)

            # /root/children
            if tail == ["root", "children"]:
                if (drive_id, "root") in self.fail_children_for:
                    return httpx.Response(500, json={"error": {"code": "generalException"}})
                return self._json({"value": self.children.get((drive_id, "root"), [])})

            # /items/{item_id}[/permissions|/children|/content]
            if len(tail) >= 2 and tail[0] == "items":
                item_id = tail[1]
                sub = tail[2:]
                if sub == ["permissions"]:
                    if (drive_id, item_id) in self.fail_permissions_for:
                        return httpx.Response(500, json={"error": {"code": "accessDenied"}})
                    return self._json({"value": self.permissions.get((drive_id, item_id), [])})
                if sub == ["children"]:
                    if (drive_id, item_id) in self.fail_children_for:
                        return httpx.Response(500, json={"error": {"code": "generalException"}})
                    return self._json({"value": self.children.get((drive_id, item_id), [])})
                if sub == ["content"]:
                    data = self.contents.get((drive_id, item_id))
                    if data is None:
                        return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
                    return httpx.Response(
                        200,
                        content=data,
                        headers={"Content-Length": str(len(data))},
                    )
                if not sub:
                    item = self.items.get((drive_id, item_id))
                    if item is None:
                        return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
                    return self._json(item)

        return httpx.Response(404, json={"error": {"code": "notFound", "path": path}})

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


@asynccontextmanager
async def _guarded_client(
    fake: FakeSharePoint, *, token: str = "sharepoint-secret-token"
) -> AsyncIterator[httpx.AsyncClient]:
    spec = SharePointConnector.oauth_spec()
    client = build_authenticated_client(
        spec,
        access_token=token,
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield client
    finally:
        await client.aclose()


async def _drain(pages: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in pages]


@pytest.fixture
def stub_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda _host: "20.190.159.0")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, _ip: url)


# --- Registration & capabilities ---------------------------------------------


def test_sharepoint_auto_discovered_by_registry() -> None:
    assert "sharepoint" in registered_types()
    connector = get_connector("sharepoint")
    assert connector is CONNECTOR
    assert get_oauth_spec(connector) is not None
    assert get_fetch_changes(connector) is not None
    assert get_map_acl(connector) is not None


# --- Config validation (INV-8) -----------------------------------------------


def test_validate_config_normalizes_and_deduplicates() -> None:
    normalized = SharePointConnector.validate_config(
        {
            "site_ids": [f" {SITE_1} ", SITE_1],
            "drive_ids": [DRIVE_DOCS, DRIVE_DOCS],
            "folder_ids": ["folder-1", "folder-1"],
            "folder_paths": ["Engineering/Specs/", "/engineering/specs", "/Legal/Contracts"],
            "collection_id": "col-123",
        }
    )
    assert normalized == {
        "site_ids": [SITE_1],
        "drive_ids": [DRIVE_DOCS],
        "folder_ids": ["folder-1"],
        "folder_paths": ["/Engineering/Specs", "/Legal/Contracts"],
    }


@pytest.mark.parametrize(
    "bad_config",
    [
        {},
        {"site_ids": []},
        {"site_ids": [123]},
        {"site_ids": ["../etc/passwd"]},
        {"site_ids": ["https://evil.test/site"]},
        {"site_ids": ["site-1?foo=bar"]},
        {"site_ids": [SITE_1], "drive_ids": []},
        {"site_ids": [SITE_1], "drive_ids": ["../bad"]},
        {"site_ids": [SITE_1], "folder_ids": []},
        {"site_ids": [SITE_1], "folder_ids": ["a/b"]},
        {"site_ids": [SITE_1], "folder_paths": []},
        {"site_ids": [SITE_1], "folder_paths": ["/"]},
        {"site_ids": [SITE_1], "folder_paths": ["/Eng/../Secrets"]},
        {"site_ids": [SITE_1], "folder_paths": ["\\windows\\path"]},
        {"site_ids": [SITE_1], "site_url": "http://169.254.169.254/latest"},
    ],
)
def test_validate_config_rejects_invalid_inputs_inv8(bad_config: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        SharePointConnector.validate_config(bad_config)
    assert exc_info.value.code == "invalid_config"


# --- Paginated site & library browsing ---------------------------------------


async def test_browse_sites_and_libraries_with_pagination(stub_egress: None) -> None:
    fake = FakeSharePoint()
    fake.site_pages = [
        [
            {
                "id": SITE_1,
                "displayName": "Engineering",
                "webUrl": "https://contoso.sharepoint.com/sites/eng",
            },
        ],
        [
            {
                "id": "site-2",
                "displayName": "Legal",
                "webUrl": "https://contoso.sharepoint.com/sites/legal",
            },
        ],
    ]
    fake.drive_pages[SITE_1] = [
        [
            {"id": DRIVE_DOCS, "name": "Documents", "driveType": "documentLibrary"},
            {"id": "personal-1", "name": "OneDrive", "driveType": "personal"},
        ],
        [
            {"id": DRIVE_LEGAL, "name": "Policies", "driveType": "documentLibrary"},
        ],
    ]

    async with _guarded_client(fake) as http:
        run = ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        sites_p1, next_site_url = await SharePointConnector.browse_sites(run, top=1)
        assert len(sites_p1) == 1
        assert sites_p1[0]["id"] == SITE_1
        assert next_site_url is not None

        sites_p2, next_site_url2 = await SharePointConnector.browse_sites(
            run, page_url=next_site_url
        )
        assert len(sites_p2) == 1
        assert sites_p2[0]["id"] == "site-2"
        assert next_site_url2 is None

        libs_p1, next_lib_url = await SharePointConnector.browse_libraries(run, site_id=SITE_1)
        # Non-documentLibrary drive ("personal") is filtered out!
        assert [lib["id"] for lib in libs_p1] == [DRIVE_DOCS]
        assert next_lib_url is not None

        libs_p2, next_lib_url2 = await SharePointConnector.browse_libraries(
            run, site_id=SITE_1, page_url=next_lib_url
        )
        assert [lib["id"] for lib in libs_p2] == [DRIVE_LEGAL]
        assert next_lib_url2 is None


# --- Full sync & selective library / folder filtering ------------------------


async def test_full_sync_selective_library_and_folder_filtering(stub_egress: None) -> None:
    fake = FakeSharePoint()
    fake.add_site(SITE_1)
    fake.add_drive(SITE_1, DRIVE_DOCS, name="Documents")
    fake.add_drive(SITE_1, DRIVE_LEGAL, name="Legal")

    fake.add_folder(
        DRIVE_DOCS,
        "f-eng",
        name="Engineering",
        parent_id="root-1",
        parent_path=f"/drives/{DRIVE_DOCS}/root:",
    )
    fake.add_folder(
        DRIVE_DOCS,
        "f-specs",
        name="Specs",
        parent_id="f-eng",
        parent_path=f"/drives/{DRIVE_DOCS}/root:/Engineering",
    )
    fake.add_folder(
        DRIVE_DOCS,
        "f-specs-archive",
        name="SpecsArchive",
        parent_id="f-eng",
        parent_path=f"/drives/{DRIVE_DOCS}/root:/Engineering",
    )
    fake.add_file(
        DRIVE_DOCS,
        "doc-in",
        name="Architecture.md",
        content=b"# SharePoint Spec",
        mime_type="text/markdown",
        parent_id="f-specs",
        parent_path=f"/drives/{DRIVE_DOCS}/root:/Engineering/Specs",
    )
    fake.add_file(
        DRIVE_DOCS,
        "doc-pdf",
        name="Report.pdf",
        content=b"%PDF-1.4 fake",
        mime_type="application/pdf",
        parent_id="f-specs",
        parent_path=f"/drives/{DRIVE_DOCS}/root:/Engineering/Specs",
    )
    fake.add_file(
        DRIVE_DOCS,
        "doc-sibling-prefix",
        name="Old.txt",
        content=b"should not match",
        mime_type="text/plain",
        parent_id="f-specs-archive",
        parent_path=f"/drives/{DRIVE_DOCS}/root:/Engineering/SpecsArchive",
    )
    fake.add_file(
        DRIVE_DOCS,
        "doc-unsupported",
        name="Installer.exe",
        content=b"MZ...",
        mime_type="application/octet-stream",
        parent_id="f-specs",
        parent_path=f"/drives/{DRIVE_DOCS}/root:/Engineering/Specs",
    )
    fake.add_file(
        DRIVE_LEGAL,
        "doc-other-lib",
        name="NDA.txt",
        content=b"excluded library",
        mime_type="text/plain",
        parent_id="root-1",
        parent_path=f"/drives/{DRIVE_LEGAL}/root:",
    )

    src = _source(
        site_ids=[SITE_1],
        drive_ids=[DRIVE_DOCS],
        folder_paths=["/Engineering/Specs"],
    )
    async with _guarded_client(fake) as http:
        res = await SharePointConnector.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert isinstance(res, FullSyncResult)
    assert res.baseline_cursor is not None
    assert res.skipped_count == 1  # Installer.exe
    by_ext = {d.external_id: d for d in res.docs}
    assert set(by_ext) == {f"item:{DRIVE_DOCS}:doc-in", f"item:{DRIVE_DOCS}:doc-pdf"}

    md_doc = by_ext[f"item:{DRIVE_DOCS}:doc-in"]
    assert md_doc.title == "Architecture.md"
    assert md_doc.text == "# SharePoint Spec"
    assert md_doc.data is None
    assert md_doc.acl is not None
    assert md_doc.acl.principals == frozenset({f"user:{ALICE_ID}"})
    assert {
        f"site:{SITE_1}",
        f"drive:{DRIVE_DOCS}",
        f"folder:{DRIVE_DOCS}:f-specs",
        f"folder:{DRIVE_DOCS}:f-eng",
    } <= md_doc.acl.scope_ids

    pdf_doc = by_ext[f"item:{DRIVE_DOCS}:doc-pdf"]
    assert pdf_doc.data == b"%PDF-1.4 fake"
    assert pdf_doc.mime_type == "application/pdf"


async def test_full_sync_skips_oversize_and_acl_unavailable_fail_closed(
    stub_egress: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeSharePoint()
    fake.add_site(SITE_1)
    fake.add_drive(SITE_1, DRIVE_DOCS)
    fake.add_file(DRIVE_DOCS, "ok-1", name="ok.txt", content=b"hello")
    fake.add_file(DRIVE_DOCS, "big-1", name="big.txt", content=b"x" * 100, declared_size=50_000_000)
    fake.add_file(DRIVE_DOCS, "no-acl", name="secret.txt", content=b"must never index")
    fake.fail_permissions_for.add((DRIVE_DOCS, "no-acl"))

    async with _guarded_client(fake) as http:
        res = await SharePointConnector.sync(
            _source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        )

    assert [d.external_id for d in res.docs] == [f"item:{DRIVE_DOCS}:ok-1"]
    assert res.skipped_count == 2


async def test_rate_limit_429_retries_cleanly(stub_egress: None) -> None:
    fake = FakeSharePoint()
    fake.add_site(SITE_1)
    fake.add_drive(SITE_1, DRIVE_DOCS)
    fake.add_file(
        DRIVE_DOCS,
        "f-1",
        name="notes.html",
        content=b"<h1>Hi</h1><script>x</script><p>Body</p>",
        mime_type="text/html",
    )
    fake.rate_limit_once.add(f"/v1.0/drives/{DRIVE_DOCS}/root/delta")

    async with _guarded_client(fake) as http:
        res = await SharePointConnector.sync(
            _source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        )
    assert len(res.docs) == 1
    assert res.docs[0].text == "Hi\nBody"


# --- Incremental sync: update, rename, delete, move, unique perms ------------


async def test_incremental_update_rename_deletion_and_broken_inheritance(stub_egress: None) -> None:
    fake = FakeSharePoint()
    fake.add_site(SITE_1)
    fake.add_drive(
        SITE_1,
        DRIVE_DOCS,
        root_permissions=[
            user_perm("alice@acme.test", roles=["owner"]),
            user_perm("bob@acme.test", roles=["read"]),
        ],
    )
    fake.add_folder(DRIVE_DOCS, "f-eng", name="Engineering")
    fake.add_file(
        DRIVE_DOCS,
        "item-1",
        name="Draft.txt",
        content=b"v1",
        parent_id="f-eng",
        parent_path=f"/drives/{DRIVE_DOCS}/root:/Engineering",
        permissions=[
            user_perm(
                "alice@acme.test",
                roles=["owner"],
                inherited_from={"driveId": DRIVE_DOCS, "id": "f-eng"},
            ),
            user_perm(
                "bob@acme.test",
                roles=["read"],
                inherited_from={"driveId": DRIVE_DOCS, "id": "f-eng"},
            ),
        ],
    )
    fake.add_file(
        DRIVE_DOCS,
        "item-2",
        name="Obsolete.txt",
        content=b"bye",
        parent_id="f-eng",
        parent_path=f"/drives/{DRIVE_DOCS}/root:/Engineering",
    )

    src = _source(site_ids=[SITE_1], drive_ids=[DRIVE_DOCS], folder_ids=["f-eng"])
    async with _guarded_client(fake) as http:
        initial = await SharePointConnector.sync(
            src, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        )
        assert initial.baseline_cursor is not None
        # Initially Bob can see item-1 (inherited from site/library).
        doc1_v1 = next(d for d in initial.docs if d.external_id == f"item:{DRIVE_DOCS}:item-1")
        assert doc1_v1.acl is not None
        assert f"user:{BOB_ID}" in doc1_v1.acl.principals

        # Now:
        # 1) item-1 is renamed to Final.txt, updated to "v2", and inheritance is BROKEN
        #    so ONLY Alice has direct access (Bob is still a site member, NOT permitted on item-1!).
        # 2) item-2 is deleted (@removed).
        # 3) item-3 is moved OUTSIDE selected folder f-eng (into root) -> tombstone!
        fake.contents[(DRIVE_DOCS, "item-1")] = b"v2 confidential"
        fake.permissions[(DRIVE_DOCS, "item-1")] = [
            user_perm("alice@acme.test", roles=["owner"]),  # direct
            user_perm(
                "bob@acme.test",
                roles=["read"],
                inherited_from={"driveId": DRIVE_DOCS, "id": "f-eng"},  # stale inherited entry
            ),
        ]
        fake.delta_tokens[f"base-{DRIVE_DOCS}"] = (
            [
                {
                    "id": "item-1",
                    "name": "Final.txt",
                    "file": {"mimeType": "text/plain"},
                    "size": 15,
                    "hasUniquePermissions": True,
                    "lastModifiedDateTime": "2026-07-19T12:00:00Z",
                    "parentReference": {
                        "driveId": DRIVE_DOCS,
                        "id": "f-eng",
                        "path": f"/drives/{DRIVE_DOCS}/root:/Engineering",
                    },
                },
                {
                    "id": "item-2",
                    "@removed": {"reason": "deleted"},
                },
                {
                    "id": "item-3",
                    "name": "MovedOut.txt",
                    "file": {"mimeType": "text/plain"},
                    "size": 5,
                    "parentReference": {
                        "driveId": DRIVE_DOCS,
                        "id": "root-1",
                        "path": f"/drives/{DRIVE_DOCS}/root:",
                    },
                },
            ],
            None,
            "tok-after",
        )

        pages = await _drain(
            SharePointConnector.fetch_changes(
                src, initial.baseline_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert page.deleted_external_ids == frozenset(
        {f"item:{DRIVE_DOCS}:item-2", f"item:{DRIVE_DOCS}:item-3"}
    )
    assert len(page.upserts) == 1
    updated = page.upserts[0]
    assert updated.external_id == f"item:{DRIVE_DOCS}:item-1"
    assert updated.title == "Final.txt"
    assert updated.text == "v2 confidential"
    assert updated.acl is not None
    # Negative AC: site member Bob lost access under broken inheritance!
    assert updated.acl.principals == frozenset({f"user:{ALICE_ID}"})
    assert f"user:{BOB_ID}" not in updated.acl.principals


async def test_folder_permission_change_emits_cascade_scope_and_reconciles(
    stub_egress: None,
) -> None:
    fake = FakeSharePoint()
    fake.add_site(SITE_1)
    fake.add_drive(SITE_1, DRIVE_DOCS)
    fake.add_folder(DRIVE_DOCS, "f-hr", name="HR")
    fake.add_file(
        DRIVE_DOCS,
        "hr-1",
        name="Comp.txt",
        content=b"salary bands",
        parent_id="f-hr",
        parent_path=f"/drives/{DRIVE_DOCS}/root:/HR",
        permissions=[user_perm("alice@acme.test", roles=["read"])],
    )

    src = _source()
    async with _guarded_client(fake) as http:
        initial = await SharePointConnector.sync(
            src, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        )
        assert initial.baseline_cursor is not None

        # Folder f-hr changes in delta (e.g. Bob revoked from folder) -> cascade re-examines hr-1
        fake.delta_tokens[f"base-{DRIVE_DOCS}"] = (
            [
                {
                    "id": "f-hr",
                    "name": "HR",
                    "folder": {"childCount": 1},
                    "parentReference": {"driveId": DRIVE_DOCS, "id": "root-1"},
                }
            ],
            None,
            "tok-after-folder",
        )
        pages = await _drain(
            SharePointConnector.fetch_changes(
                src, initial.baseline_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )

    assert len(pages) == 1
    assert pages[0].integrity is PageIntegrity.COMPLETE
    assert f"folder:{DRIVE_DOCS}:f-hr" in pages[0].stale_scope_ids
    assert [d.external_id for d in pages[0].upserts] == [f"item:{DRIVE_DOCS}:hr-1"]


async def test_library_root_permission_change_and_removed_drive_emit_stale_scope(
    stub_egress: None,
) -> None:
    fake = FakeSharePoint()
    fake.add_site(SITE_1)
    fake.add_drive(SITE_1, DRIVE_DOCS, root_permissions=[user_perm("alice@acme.test")])
    fake.add_drive(SITE_1, DRIVE_LEGAL, root_permissions=[user_perm("alice@acme.test")])
    fake.add_file(DRIVE_DOCS, "d-1", name="Guide.txt", content=b"guide")

    src = _source()
    async with _guarded_client(fake) as http:
        initial = await SharePointConnector.sync(
            src, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        )
        assert initial.baseline_cursor is not None

        # Mutate DRIVE_DOCS root permissions and remove DRIVE_LEGAL from site drives.
        fake.permissions[(DRIVE_DOCS, "root-1")] = [user_perm("bob@acme.test")]
        fake.drives[SITE_1] = [d for d in fake.drives[SITE_1] if d["id"] == DRIVE_DOCS]
        fake.delta_tokens[f"base-{DRIVE_DOCS}"] = ([], None, "tok-root-perm")

        pages = await _drain(
            SharePointConnector.fetch_changes(
                src, initial.baseline_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )

    assert len(pages) == 1
    assert pages[0].integrity is PageIntegrity.COMPLETE
    assert f"drive:{DRIVE_DOCS}" in pages[0].stale_scope_ids
    assert f"drive:{DRIVE_LEGAL}" in pages[0].stale_scope_ids


async def test_cascade_budget_exhaustion_reports_incomplete(stub_egress: None) -> None:
    fake = FakeSharePoint()
    fake.add_site(SITE_1)
    fake.add_drive(SITE_1, DRIVE_DOCS)
    fake.add_folder(DRIVE_DOCS, "f-huge", name="Huge")
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_file(
            DRIVE_DOCS,
            f"file-{idx}",
            name=f"doc-{idx}.txt",
            content=b"body",
            parent_id="f-huge",
            parent_path=f"/drives/{DRIVE_DOCS}/root:/Huge",
            add_to_initial_delta=False,
        )

    cursor = json.dumps(
        {
            "v": 1,
            "sites": [SITE_1],
            "drive_ids": None,
            "folder_ids": None,
            "folder_paths": None,
            "drives": {
                f"{SITE_1}|{DRIVE_DOCS}": {
                    "delta_link": fake.delta_url(DRIVE_DOCS, "tok-huge"),
                    "root_id": "root-1",
                    "drive_perm_hash": None,
                }
            },
        }
    )
    fake.delta_tokens["tok-huge"] = (
        [{"id": "f-huge", "name": "Huge", "folder": {"childCount": _CASCADE_REFETCH_BUDGET + 1}}],
        None,
        "tok-huge-2",
    )

    async with _guarded_client(fake) as http:
        pages = await _drain(
            SharePointConnector.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert any(p.integrity is PageIntegrity.INCOMPLETE for p in pages)


# --- Expired cursor vs transient fault ---------------------------------------


@pytest.mark.parametrize("mode", ["410", "400_sync_state", "corrupt_json", "scope_changed"])
async def test_expired_cursor_raises_before_any_page(stub_egress: None, mode: str) -> None:
    fake = FakeSharePoint()
    fake.add_site(SITE_1)
    fake.add_drive(SITE_1, DRIVE_DOCS)
    fake.expired_tokens.add("tok-410")
    fake.expired_400_tokens.add("tok-400")

    if mode == "corrupt_json":
        cursor = "not-valid-json"
    elif mode == "scope_changed":
        cursor = json.dumps(
            {
                "v": 1,
                "sites": ["other-site"],
                "drive_ids": None,
                "folder_ids": None,
                "folder_paths": None,
                "drives": {},
            }
        )
    else:
        tok = "tok-410" if mode == "410" else "tok-400"
        cursor = json.dumps(
            {
                "v": 1,
                "sites": [SITE_1],
                "drive_ids": None,
                "folder_ids": None,
                "folder_paths": None,
                "drives": {
                    f"{SITE_1}|{DRIVE_DOCS}": {
                        "delta_link": fake.delta_url(DRIVE_DOCS, tok),
                        "root_id": "root-1",
                        "drive_perm_hash": None,
                    }
                },
            }
        )

    yielded: list[SyncPage] = []
    async with _guarded_client(fake) as http:
        with pytest.raises(CursorExpiredError):
            async for page in SharePointConnector.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            ):
                yielded.append(page)
    assert yielded == []


async def test_transient_500_raises_connector_error_not_cursor_expired(stub_egress: None) -> None:
    fake = FakeSharePoint()
    fake.add_site(SITE_1)
    fake.add_drive(SITE_1, DRIVE_DOCS)
    fake.fault_tokens.add("tok-500")
    cursor = json.dumps(
        {
            "v": 1,
            "sites": [SITE_1],
            "drive_ids": None,
            "folder_ids": None,
            "folder_paths": None,
            "drives": {
                f"{SITE_1}|{DRIVE_DOCS}": {
                    "delta_link": fake.delta_url(DRIVE_DOCS, "tok-500"),
                    "root_id": "root-1",
                    "drive_perm_hash": None,
                }
            },
        }
    )

    async with _guarded_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(
                SharePointConnector.fetch_changes(
                    _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
                )
            )
    assert not isinstance(exc_info.value, CursorExpiredError)
    assert exc_info.value.code == "sharepoint_api_error"


# --- SSRF guard & egress pinning ---------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://graph.microsoft.com/v1.0/sites",
        "https://evil.test/v1.0/sites",
        "https://169.254.169.254/v1.0/sites",
        "https://graph.microsoft.com:8443/v1.0/sites",
        "https://graph.microsoft.com@evil.test/v1.0/sites",
        "https://contoso.sharepoint.com/_api/web",
        "https://graph.microsoft.com/beta/sites",
    ],
)
def test_validate_graph_url_rejects_ssrf_and_off_host_links(bad_url: str) -> None:
    with pytest.raises(ConnectorError) as exc_info:
        validate_graph_url(bad_url)
    assert exc_info.value.code == "sharepoint_api_error"
    with pytest.raises(CursorExpiredError):
        validate_graph_url(bad_url, as_cursor=True)


async def test_off_host_next_link_from_graph_is_blocked(stub_egress: None) -> None:
    fake = FakeSharePoint()
    fake.site_pages = [[{"id": SITE_1, "displayName": "Eng"}], [{"id": "s2", "displayName": "L"}]]
    fake.inject_off_host_next_link = "https://169.254.169.254/latest/meta-data"

    async with _guarded_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await SharePointConnector.browse_sites(ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert exc_info.value.code == "sharepoint_api_error"


async def test_authenticated_client_blocks_off_allowlist_egress() -> None:
    fake = FakeSharePoint()
    async with _guarded_client(fake) as http:
        with pytest.raises(EgressNotAllowedError):
            await http.get("https://contoso.sharepoint.com/secret")
        with pytest.raises(EgressNotAllowedError):
            await http.get("http://graph.microsoft.com/v1.0/me")


# --- Negative INV-1 / INV-2 / INV-4 tests ------------------------------------


def test_inv1_cross_tenant_user_never_resolves_in_acl() -> None:
    """INV-1: Tenant A's identity snapshot must never admit Tenant B's user."""
    tenant_a_ctx = AclMappingContext(
        email_to_user_id={"alice@tenant-a.test": ALICE_ID},
        evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
    )
    raw: Mapping[str, object] = {
        "permissions": [
            user_perm("bob@tenant-b.test", roles=["read"]),
        ]
    }
    assert SharePointConnector.map_acl(raw, tenant_a_ctx) == frozenset()


def test_inv2_unknown_principals_and_site_groups_never_widen_access() -> None:
    """INV-2: SharePoint siteGroup, unmapped Entra group, org link, password link,
    expiring link, sp.limited access, and unknown roles all fail closed."""
    raw: Mapping[str, object] = {
        "permissions": [
            {
                "roles": ["read"],
                "grantedToV2": {"siteGroup": {"id": "5", "displayName": "Site Members"}},
            },
            {
                "roles": ["read"],
                "grantedToV2": {"group": {"id": "aad-unknown", "email": "all@acme.test"}},
            },
            {"roles": ["read"], "grantedToV2": {"application": {"id": "app-1"}}},
            {"roles": ["read"], "link": {"scope": "organization", "type": "view"}},
            {
                "roles": ["read"],
                "hasPassword": True,
                "link": {"scope": "anonymous", "type": "view"},
            },
            {
                "roles": ["read"],
                "expirationDateTime": "2099-01-01T00:00:00Z",
                "grantedToV2": {"user": {"email": "alice@acme.test"}},
            },
            {"roles": ["sp.limited access"], "grantedToV2": {"user": {"email": "alice@acme.test"}}},
            {"roles": ["futureRole"], "grantedToV2": {"user": {"email": "alice@acme.test"}}},
        ]
    }
    assert SharePointConnector.map_acl(raw, DEFAULT_CTX) == frozenset()


def test_inv2_scim_synced_entra_group_resolves_only_when_active_in_ctx() -> None:
    """Entra ID group resolves to group:<uuid> ONLY when present in AclMappingContext."""
    raw: Mapping[str, object] = {
        "permissions": [
            {
                "roles": ["read"],
                "grantedToV2": {
                    "group": {
                        "id": "aad-grp-eng",
                        "email": "eng@acme.test",
                        "displayName": "Engineering",
                    }
                },
            }
        ]
    }
    # Without synced groups in ctx -> fail closed
    assert SharePointConnector.map_acl(raw, DEFAULT_CTX) == frozenset()

    # With synced active external group in ctx -> maps to group:<uuid>
    ctx_with_group = AclMappingContext(
        email_to_user_id=DEFAULT_CTX.email_to_user_id,
        evaluated_at=DEFAULT_CTX.evaluated_at,
        group_external_id_to_id={"aad-grp-eng": GROUP_ENG_ID},
    )
    assert SharePointConnector.map_acl(raw, ctx_with_group) == frozenset({f"group:{GROUP_ENG_ID}"})


async def test_inv4_auth_token_never_on_client_headers_and_401_fails_closed(
    stub_egress: None,
) -> None:
    """INV-4: Credential lives in guarded transport only; 401 never leaks token."""
    secret_tok = "eyJhbGciOiJSUzI1NiJ9.super-secret-sharepoint-token"
    fake = FakeSharePoint()
    fake.fail_all = True
    fake.fail_status = 401

    async with _guarded_client(fake, token=secret_tok) as http:
        assert "authorization" not in {k.lower() for k in http.headers}
        health = await SharePointConnector.health(
            _source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        )
        assert health.healthy is False
        assert secret_tok not in (health.detail or "")

        with pytest.raises(ConnectorError) as exc_info:
            await SharePointConnector.sync(
                _source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        assert exc_info.value.code == "sharepoint_api_error"
        assert secret_tok not in exc_info.value.detail
