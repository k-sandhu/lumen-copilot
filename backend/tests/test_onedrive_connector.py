"""Unit, delta, selective-scope, and negative security tests for OneDrive (Issue #955).

Covers:
* auto-discovery registration & read-only Entra OAuth 2.0 spec;
* strict config validation (INV-8);
* paged tree browsing & dry-run scope preview;
* full sync (``my_drive``, ``selected`` folders/files/paths, ``drive``);
* incremental ``/root/delta`` replay (renames, moves in/out of scope,
  tombstones, folder/ancestor permission cascades, expired cursors, 429 retry);
* pure fail-closed ACL mirroring (users, SCIM groups, anonymous vs org links,
  inheritance reduction, expiry, password, metadata view, unknown roles/types);
* negative security invariants: INV-1 (cross-tenant isolation), INV-2 (fail-closed
  on unresolvable/revoked ACLs), INV-4 (revoked token 401 fails closed),
  SSRF/host-pinning (off-host ``@odata.nextLink``/``deltaLink`` & unpinned
  ``@microsoft.graph.downloadUrl`` never dialled).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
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
    PageIntegrity,
    SyncPage,
)
from app.connectors.oauth import build_authenticated_client
from app.connectors.onedrive import CONNECTOR, OneDriveConnector
from app.connectors.onedrive.acl import CONTENT_READ_ROLES, map_acl
from app.connectors.onedrive.api import GRAPH_API_BASE, validate_graph_url
from app.connectors.onedrive.connector import (
    _CASCADE_REFETCH_BUDGET,
    _encode_cursor,
    _folder_scope_id,
    _item_external_id,
)
from app.connectors.registry import get_connector, registered_types
from app.domain.entities import Source, SourceStatus

DRIVE_ID = "b!drive-acme-01"
ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
TENANT_B_USER_ID = uuid.UUID("99999999-9999-4999-8999-999999999999")
ENG_GROUP_ID = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": ALICE_ID, "bob@acme.test": BOB_ID},
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)

SCIM_GROUP_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": ALICE_ID},
    group_email_to_id={"eng@acme.test": ENG_GROUP_ID},
    group_external_id_to_id={"grp-eng-oid": ENG_GROUP_ID},
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)


def _source(
    *,
    mode: str = "selected",
    drive_id: str | None = DRIVE_ID,
    folder_ids: list[str] | None = None,
    file_ids: list[str] | None = None,
    folder_paths: list[str] | None = None,
    include_subfolders: bool = True,
    tenant_id: uuid.UUID | None = None,
) -> Source:
    now = datetime.now(UTC)
    cfg: dict[str, object] = {"mode": mode}
    if drive_id is not None and mode != "my_drive":
        cfg["drive_id"] = drive_id
    if folder_ids:
        cfg["folder_ids"] = folder_ids
    if file_ids:
        cfg["file_ids"] = file_ids
    if folder_paths:
        cfg["folder_paths"] = folder_paths
    if mode != "my_drive":
        cfg["include_subfolders"] = include_subfolders
    validated = OneDriveConnector.validate_config(cfg)
    return Source(
        id=uuid.uuid4(),
        tenant_id=tenant_id or uuid.uuid4(),
        owner_id=ALICE_ID,
        type="onedrive",
        config=validated,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


def user_perm(
    email: str,
    *,
    roles: list[str] | None = None,
    inherited_from: dict[str, str] | None = None,
    include_inherited_key: bool = False,
    **extra: object,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": f"perm-{email}",
        "roles": roles if roles is not None else ["read"],
        "grantedToV2": {"user": {"email": email}},
    }
    if inherited_from is not None or include_inherited_key:
        entry["inheritedFrom"] = inherited_from
    entry.update(extra)
    return entry


class FakeOneDrive:
    """Scriptable Microsoft Graph v1.0 OneDrive REST server for hermetic testing."""

    def __init__(self, *, drive_id: str = DRIVE_ID, me_email: str = "admin@acme.test") -> None:
        self.drive_id = drive_id
        self.me_email = me_email
        self.items: dict[str, dict[str, Any]] = {}
        self.permissions: dict[str, list[dict[str, Any]]] = {}
        self.contents: dict[str, bytes] = {}
        self.path_to_id: dict[str, str] = {}
        self.delta_pages: dict[str, dict[str, Any]] = {}
        self.baseline_token = "baseline-0"
        self.fail_status: int | None = None
        self.fail_children_of: set[str] = set()
        self.fail_items: set[str] = set()
        self.fail_permissions_of: dict[str, int] = {}
        self.fail_content_of: dict[str, int] = {}
        self.rate_limit_once_paths: set[str] = set()
        self.rate_limit_always_paths: set[str] = set()
        self.child_page_size: int | None = None
        self.requests: list[httpx.Request] = []

    def delta_url(self, token: str) -> str:
        return f"{GRAPH_API_BASE}/drives/{self.drive_id}/root/delta?token={token}"

    def add_folder(
        self,
        folder_id: str,
        *,
        name: str,
        parent_id: str | None = None,
        path: str | None = None,
    ) -> dict[str, Any]:
        parent_path = self._parent_graph_path(parent_id)
        item: dict[str, Any] = {
            "id": folder_id,
            "name": name,
            "folder": {"childCount": 0},
            "parentReference": {
                "driveId": self.drive_id,
                "id": parent_id or "root-id",
                "path": parent_path,
            },
            "webUrl": f"https://contoso-my.sharepoint.com/personal/alice/Documents/{name}",
        }
        self.items[folder_id] = item
        full_path = path or self._join_path(parent_path, name)
        self.path_to_id[full_path.casefold()] = folder_id
        return item

    def add_file(
        self,
        item_id: str,
        *,
        name: str,
        parent_id: str | None = None,
        mime_type: str = "text/markdown",
        content: bytes = b"# Hello\nOneDrive content.",
        declared_size: int | None = None,
        permissions: list[dict[str, Any]] | None = None,
        modified: str = "2026-07-18T10:00:00Z",
        download_url: str | None = None,
        unique_permissions: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        parent_path = self._parent_graph_path(parent_id)
        item: dict[str, Any] = {
            "id": item_id,
            "name": name,
            "size": len(content) if declared_size is None else declared_size,
            "file": {"mimeType": mime_type},
            "lastModifiedDateTime": modified,
            "parentReference": {
                "driveId": self.drive_id,
                "id": parent_id or "root-id",
                "path": parent_path,
            },
            "webUrl": f"https://contoso-my.sharepoint.com/personal/alice/Documents/{name}",
        }
        if download_url is not None:
            item["@microsoft.graph.downloadUrl"] = download_url
        if unique_permissions:
            item["inheritedPermissionsDisabled"] = True
        if extra:
            item.update(extra)
        self.items[item_id] = item
        self.contents[item_id] = content
        self.permissions[item_id] = (
            permissions if permissions is not None else [user_perm("alice@acme.test")]
        )
        return item

    def set_delta_page(
        self,
        token: str,
        *,
        items: list[dict[str, Any]],
        next_link: str | None = None,
        delta_link: str | None = None,
    ) -> None:
        page: dict[str, Any] = {"value": items}
        if next_link is not None:
            page["@odata.nextLink"] = next_link
        if delta_link is not None:
            page["@odata.deltaLink"] = delta_link
        self.delta_pages[token] = page

    def _parent_graph_path(self, parent_id: str | None) -> str:
        if parent_id is None:
            return "/drive/root:"
        parent = self.items.get(parent_id)
        if parent is None:
            return f"/drive/root:/{parent_id}"
        p_path = str(parent.get("parentReference", {}).get("path", "/drive/root:"))
        p_name = str(parent.get("name", parent_id))
        if p_path.endswith("/root:"):
            return f"/drive/root:/{p_name}"
        return f"{p_path}/{p_name}"

    @staticmethod
    def _join_path(parent_graph_path: str, name: str) -> str:
        suffix = parent_graph_path.split("/root:", 1)[-1].rstrip("/")
        return f"{suffix}/{name}" if suffix else f"/{name}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        params = request.url.params

        if self.fail_status is not None:
            return httpx.Response(self.fail_status, json={"error": {"code": "forcedFailure"}})

        if path in self.rate_limit_always_paths:
            return httpx.Response(429, headers={"Retry-After": "0"})
        if path in self.rate_limit_once_paths:
            self.rate_limit_once_paths.remove(path)
            return httpx.Response(429, headers={"Retry-After": "0"})

        if path == "/v1.0/me":
            return self._json({"mail": self.me_email, "userPrincipalName": self.me_email})

        if path == "/v1.0/me/drive" or path == f"/v1.0/drives/{self.drive_id}":
            return self._json({"id": self.drive_id, "driveType": "business"})

        if path == f"/v1.0/drives/{self.drive_id}/root/delta":
            token = params.get("token", "")
            if token == "latest":
                return self._json(
                    {"value": [], "@odata.deltaLink": self.delta_url(self.baseline_token)}
                )
            if token == "expired-410":
                return httpx.Response(410, json={"error": {"code": "resyncRequired"}})
            if token == "expired-400":
                return httpx.Response(400, json={"error": {"code": "syncStateNotFound"}})
            if token == "fault-500":
                return httpx.Response(500, json={"error": {"code": "generalException"}})
            if token == "auth-401":
                return httpx.Response(401, json={"error": {"code": "InvalidAuthenticationToken"}})
            page = self.delta_pages.get(token)
            if page is None:
                return self._json(
                    {"value": [], "@odata.deltaLink": self.delta_url(f"{token}-next")}
                )
            return self._json(page)

        if path.startswith(f"/v1.0/drives/{self.drive_id}/root:") and path.endswith(":"):
            raw_path = unquote(path.split("/root:", 1)[1][:-1])
            item_id = self.path_to_id.get(raw_path.casefold())
            if item_id is None:
                return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
            return self._json(dict(self.items[item_id]))

        if path == f"/v1.0/drives/{self.drive_id}/root/children":
            if "__root__" in self.fail_children_of:
                return httpx.Response(500, json={"error": {"code": "generalException"}})
            return self._children_response("root-id", request)

        if path.endswith("/children") and "/items/" in path:
            folder_id = unquote(path.split("/items/")[1].split("/")[0])
            if folder_id in self.fail_children_of:
                return httpx.Response(500, json={"error": {"code": "generalException"}})
            return self._children_response(folder_id, request)

        if path.endswith("/permissions") and "/items/" in path:
            item_id = unquote(path.split("/items/")[1].split("/")[0])
            if item_id in self.fail_permissions_of:
                return httpx.Response(
                    self.fail_permissions_of[item_id], json={"error": {"code": "aclError"}}
                )
            return self._json({"value": self.permissions.get(item_id, [])})

        if path.endswith("/content") and "/items/" in path:
            item_id = unquote(path.split("/items/")[1].split("/")[0])
            if item_id in self.fail_content_of:
                return httpx.Response(
                    self.fail_content_of[item_id], json={"error": {"code": "downloadError"}}
                )
            data = self.contents.get(item_id, b"")
            return httpx.Response(200, content=data, headers={"Content-Length": str(len(data))})

        if "/items/" in path:
            item_id = unquote(path.rsplit("/items/", 1)[1])
            if item_id in self.fail_items:
                return httpx.Response(500, json={"error": {"code": "generalException"}})
            item = self.items.get(item_id)
            if item is None:
                return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
            return self._json(dict(item))

        return httpx.Response(404, json={"error": {"code": "itemNotFound"}})

    def _children_response(self, parent_id: str, request: httpx.Request) -> httpx.Response:
        children = [
            dict(item)
            for item in self.items.values()
            if item.get("parentReference", {}).get("id") == parent_id
        ]
        skip = int(request.url.params.get("$skip", "0"))
        limit = self.child_page_size or int(request.url.params.get("$top", "100"))
        page = children[skip : skip + limit]
        payload: dict[str, Any] = {"value": page}
        if skip + limit < len(children):
            base = f"https://graph.microsoft.com{request.url.path}"
            payload["@odata.nextLink"] = f"{base}?$top={limit}&$skip={skip + limit}"
        return self._json(payload)

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


@asynccontextmanager
async def _guarded_client(fake: FakeOneDrive) -> AsyncIterator[httpx.AsyncClient]:
    spec = CONNECTOR.oauth_spec()
    client = build_authenticated_client(
        spec,
        access_token="onedrive-test-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield client
    finally:
        await client.aclose()


async def _drain(pages: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in pages]


@pytest.fixture(autouse=True)
def _stub_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "20.190.159.0")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)


# =============================================================================
# Registration, OAuth spec, health, identity probe
# =============================================================================


def test_onedrive_auto_discovered_in_registry() -> None:
    assert "onedrive" in registered_types()
    assert get_connector("onedrive") is CONNECTOR


def test_oauth_spec_is_read_only_and_host_pinned() -> None:
    spec = CONNECTOR.oauth_spec()
    assert spec.authorize_url == "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
    assert spec.token_url == "https://login.microsoftonline.com/common/oauth2/v2.0/token"
    assert spec.allowed_hosts == ("login.microsoftonline.com", "graph.microsoft.com")
    assert "Files.Read.All" in spec.scopes
    assert "User.Read" in spec.scopes
    assert "offline_access" in spec.scopes
    assert not any("Write" in s for s in spec.scopes)


async def test_health_and_account_email() -> None:
    fake = FakeOneDrive(me_email="owner@acme.test")
    async with _guarded_client(fake) as http:
        assert await CONNECTOR.fetch_account_email(http) == "owner@acme.test"
        health = await CONNECTOR.health(_source(mode="my_drive"), ConnectorRun(http=http))
        assert health.healthy is True
        assert health.detail == "owner@acme.test"


async def test_health_reports_fault_on_revoked_token_without_raising() -> None:
    fake = FakeOneDrive()
    fake.fail_status = 401
    async with _guarded_client(fake) as http:
        assert await CONNECTOR.fetch_account_email(http) is None
        health = await CONNECTOR.health(_source(mode="my_drive"), ConnectorRun(http=http))
        assert health.healthy is False


# =============================================================================
# Config validation (INV-8)
# =============================================================================


@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"mode": "my_drive"}, {"mode": "my_drive"}),
        (
            {
                "mode": "selected",
                "folder_ids": ["f1", "f1", "f2"],
                "file_ids": ["doc1"],
                "folder_paths": ["/Engineering/", "/engineering"],
            },
            {
                "mode": "selected",
                "folder_ids": ["f1", "f2"],
                "file_ids": ["doc1"],
                "folder_paths": ["/Engineering"],
                "include_subfolders": True,
            },
        ),
        (
            {"mode": "drive", "drive_id": "b!d1", "include_subfolders": False},
            {"mode": "drive", "drive_id": "b!d1", "include_subfolders": False},
        ),
    ],
)
def test_validate_config_normalizes_valid_inputs(
    raw: dict[str, object], expected: dict[str, object]
) -> None:
    assert CONNECTOR.validate_config(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"mode": "sharepoint"},
        {"mode": "my_drive", "drive_id": "b!1"},
        {"mode": "my_drive", "folder_ids": ["f1"]},
        {"mode": "selected"},
        {"mode": "selected", "folder_ids": [], "file_ids": [], "folder_paths": []},
        {"mode": "drive"},
        {"mode": "drive", "drive_id": "../evil"},
        {"mode": "selected", "folder_ids": "not-a-list"},
        {"mode": "selected", "folder_ids": [".."]},
        {"mode": "selected", "file_ids": ["a/b"]},
        {"mode": "selected", "folder_paths": ["Engineering"]},
        {"mode": "selected", "folder_paths": ["/"]},
        {"mode": "selected", "folder_paths": ["/Eng/../Secret"]},
        {"mode": "selected", "folder_paths": ["/Eng?x=1"]},
        {"mode": "selected", "folder_paths": ["/Eng\x00"]},
        {"mode": "selected", "folder_ids": ["f1"], "include_subfolders": "true"},
        {"mode": "selected", "folder_ids": ["f1"], "extra_field": 1},
    ],
)
def test_validate_config_rejects_invalid_inputs_inv8(bad: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad)
    assert exc_info.value.code == "invalid_config"


# =============================================================================
# Paged tree browsing & scope preview (AC-1)
# =============================================================================


async def test_browse_tree_paginates_and_classifies_entries() -> None:
    fake = FakeOneDrive()
    fake.child_page_size = 2
    fake.add_folder("f-eng", name="Engineering")
    fake.add_file("d-1", name="Readme.md", content=b"hi")
    fake.add_file("d-2", name="Installer.exe", mime_type="application/octet-stream", content=b"bin")

    async with _guarded_client(fake) as http:
        src = _source(mode="my_drive")
        page1 = await CONNECTOR.browse_tree(src, ConnectorRun(http=http), page_size=2)
        assert page1["drive_id"] == DRIVE_ID
        assert len(page1["items"]) == 2  # type: ignore[arg-type]
        assert isinstance(page1["next_link"], str)

        page2 = await CONNECTOR.browse_tree(
            src, ConnectorRun(http=http), next_link=str(page1["next_link"]), page_size=2
        )
        assert page2["next_link"] is None
        all_items = [*page1["items"], *page2["items"]]  # type: ignore[misc]
        by_id = {item["id"]: item for item in all_items}
        assert by_id["f-eng"]["kind"] == "folder"
        assert by_id["d-1"]["supported"] is True
        assert by_id["d-2"]["supported"] is False


async def test_preview_scope_counts_without_downloading_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeOneDrive()
    fake.add_folder("f-eng", name="Engineering")
    fake.add_file("d-ok", name="Spec.md", parent_id="f-eng", content=b"small")
    fake.add_file(
        "d-bin",
        name="Archive.zip",
        parent_id="f-eng",
        mime_type="application/zip",
        content=b"PK",
    )
    fake.add_file(
        "d-big",
        name="Huge.pdf",
        parent_id="f-eng",
        mime_type="application/pdf",
        declared_size=50 * 1024 * 1024,
        content=b"x",
    )

    async with _guarded_client(fake) as http:
        src = _source(
            mode="selected",
            folder_ids=["f-eng"],
            folder_paths=["/MissingFolder"],
        )
        preview = await CONNECTOR.preview_scope(src, ConnectorRun(http=http))
        assert preview["estimated_file_count"] == 1
        assert preview["unsupported_count"] == 1
        assert preview["oversize_count"] == 1
        assert preview["missing_folder_paths"] == ["/MissingFolder"]
        assert preview["skipped_count"] == 3
        # Preview never downloads /content!
        assert not any(req.url.path.endswith("/content") for req in fake.requests)


# =============================================================================
# Full sync: selective folders/files, content formats, baseline cursor
# =============================================================================


async def test_sync_selective_folders_paths_and_files_excludes_unselected() -> None:
    fake = FakeOneDrive()
    fake.add_folder("f-eng", name="Engineering")
    fake.add_folder("f-sub", name="RFCs", parent_id="f-eng")
    fake.add_folder("f-finance", name="Finance")
    fake.add_folder("f-private", name="Private")

    fake.add_file("d-eng", name="Spec.md", parent_id="f-eng", content=b"# Spec\nBody")
    fake.add_file(
        "d-rfc",
        name="RFC-1.html",
        parent_id="f-sub",
        mime_type="text/html",
        content=(
            b"<html><script>evil()</script><body><h1>RFC 1</h1>" b"<p>Clean text.</p></body></html>"
        ),
    )
    fake.add_file(
        "d-fin",
        name="Budget.pdf",
        parent_id="f-finance",
        mime_type="application/pdf",
        content=b"%PDF-1.7...",
    )
    fake.add_file("d-pick", name="Individual.txt", parent_id="f-private", content=b"Picked file")
    fake.add_file("d-secret", name="Unselected.md", parent_id="f-private", content=b"Must not sync")

    async with _guarded_client(fake) as http:
        src = _source(
            mode="selected",
            folder_ids=["f-eng"],
            folder_paths=["/Finance"],
            file_ids=["d-pick"],
            include_subfolders=True,
        )
        result = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    by_ext = {doc.external_id: doc for doc in result.docs}
    assert set(by_ext) == {
        _item_external_id(DRIVE_ID, "d-eng"),
        _item_external_id(DRIVE_ID, "d-rfc"),
        _item_external_id(DRIVE_ID, "d-fin"),
        _item_external_id(DRIVE_ID, "d-pick"),
    }
    # HTML script stripped
    rfc = by_ext[_item_external_id(DRIVE_ID, "d-rfc")]
    assert "evil()" not in rfc.text
    assert "Clean text." in rfc.text
    assert rfc.acl is not None
    assert _folder_scope_id(DRIVE_ID, "f-eng") in rfc.acl.scope_ids
    assert _folder_scope_id(DRIVE_ID, "f-sub") in rfc.acl.scope_ids

    # PDF passed through as binary data
    fin = by_ext[_item_external_id(DRIVE_ID, "d-fin")]
    assert fin.data == b"%PDF-1.7..."
    assert fin.mime_type == "application/pdf"

    # Baseline cursor captured BEFORE enumeration
    assert result.baseline_cursor is not None
    delta_idx = next(i for i, r in enumerate(fake.requests) if r.url.path.endswith("/root/delta"))
    children_idx = next(i for i, r in enumerate(fake.requests) if r.url.path.endswith("/children"))
    assert delta_idx < children_idx


async def test_sync_include_subfolders_false_skips_nested_folders() -> None:
    fake = FakeOneDrive()
    fake.add_folder("f-eng", name="Engineering")
    fake.add_folder("f-sub", name="Deep", parent_id="f-eng")
    fake.add_file("d-top", name="Top.md", parent_id="f-eng", content=b"top")
    fake.add_file("d-deep", name="Deep.md", parent_id="f-sub", content=b"deep")

    async with _guarded_client(fake) as http:
        src = _source(mode="selected", folder_ids=["f-eng"], include_subfolders=False)
        result = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert [d.external_id for d in result.docs] == [_item_external_id(DRIVE_ID, "d-top")]


async def test_sync_skips_oversize_and_unresolvable_acl_fail_closed() -> None:
    fake = FakeOneDrive()
    fake.add_folder("f-eng", name="Engineering")
    fake.add_file("d-ok", name="Good.md", parent_id="f-eng", content=b"good")
    # Lying declared size (10 bytes), actual body exceeds 1 MiB cap if we test with small cap,
    # or declared size > 20 MiB default cap.
    fake.add_file(
        "d-huge",
        name="Huge.txt",
        parent_id="f-eng",
        declared_size=25 * 1024 * 1024,
        content=b"x",
    )
    fake.add_file("d-noacl", name="NoAcl.md", parent_id="f-eng", content=b"secret")
    fake.fail_permissions_of["d-noacl"] = 500

    async with _guarded_client(fake) as http:
        src = _source(mode="selected", folder_ids=["f-eng"])
        result = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert [d.external_id for d in result.docs] == [_item_external_id(DRIVE_ID, "d-ok")]
    assert result.skipped_count == 2


# =============================================================================
# Incremental delta sync: rename, move-out, deletion, cascade, cursor expiry
# =============================================================================


async def test_delta_rename_preserves_identity_and_move_out_deletes() -> None:
    fake = FakeOneDrive()
    fake.add_folder("f-eng", name="Engineering")
    fake.add_folder("f-other", name="Other")
    renamed = fake.add_file(
        "d-1", name="Spec-v2-Renamed.md", parent_id="f-eng", content=b"updated body"
    )
    moved_out = fake.add_file(
        "d-2", name="MovedOut.md", parent_id="f-other", content=b"outside now"
    )
    fake.set_delta_page(
        "tok-1",
        items=[
            renamed,
            moved_out,
            {"id": "d-3", "@removed": {"reason": "deleted"}},
        ],
        delta_link=fake.delta_url("tok-2"),
    )

    cursor = _encode_cursor(
        drive_id=DRIVE_ID,
        delta_link=fake.delta_url("tok-1"),
        selected_folder_ids=("f-eng",),
    )
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(mode="selected", folder_ids=["f-eng"]),
                cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity == PageIntegrity.COMPLETE
    assert len(page.upserts) == 1
    assert page.upserts[0].external_id == _item_external_id(DRIVE_ID, "d-1")
    assert page.upserts[0].title == "Spec-v2-Renamed.md"
    assert page.deleted_external_ids == frozenset(
        {
            _item_external_id(DRIVE_ID, "d-2"),
            _item_external_id(DRIVE_ID, "d-3"),
        }
    )


async def test_delta_ancestor_cascade_refetches_only_selected_scope() -> None:
    fake = FakeOneDrive()
    parent = fake.add_folder("f-root-org", name="Company")
    fake.add_folder("f-eng", name="Engineering", parent_id="f-root-org")
    fake.add_folder("f-hr", name="HR", parent_id="f-root-org")
    fake.add_file("d-eng", name="Eng.md", parent_id="f-eng", content=b"eng")
    fake.add_file("d-hr", name="Salaries.md", parent_id="f-hr", content=b"hr secret")
    fake.set_delta_page("tok-anc", items=[parent], delta_link=fake.delta_url("tok-anc-next"))

    cursor = _encode_cursor(
        drive_id=DRIVE_ID,
        delta_link=fake.delta_url("tok-anc"),
        selected_folder_ids=("f-eng",),
    )
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(mode="selected", folder_ids=["f-eng"]),
                cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 1
    assert _folder_scope_id(DRIVE_ID, "f-root-org") in pages[0].stale_scope_ids
    # Only Engineering was re-fetched; HR sibling was NEVER touched!
    assert [d.external_id for d in pages[0].upserts] == [_item_external_id(DRIVE_ID, "d-eng")]


async def test_delta_access_revocation_updates_acl_to_empty() -> None:
    fake = FakeOneDrive()
    fake.add_folder("f-eng", name="Engineering")
    item = fake.add_file(
        "d-revoked",
        name="Secret.md",
        parent_id="f-eng",
        content=b"secret",
        permissions=[],  # Alice's access was removed
    )
    fake.set_delta_page("tok-rev", items=[item], delta_link=fake.delta_url("tok-rev-next"))
    cursor = _encode_cursor(
        drive_id=DRIVE_ID,
        delta_link=fake.delta_url("tok-rev"),
        selected_folder_ids=("f-eng",),
    )

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(mode="selected", folder_ids=["f-eng"]),
                cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert pages[0].upserts[0].acl is not None
    assert pages[0].upserts[0].acl.principals == frozenset()


async def test_delta_expired_cursors_raise_cursor_expired_error() -> None:
    fake = FakeOneDrive()
    src = _source(mode="selected", folder_ids=["f-eng"])
    bad_cursors = [
        "",
        "not-json",
        json.dumps({"v": 999}),
        _encode_cursor(
            drive_id=DRIVE_ID,
            delta_link=fake.delta_url("expired-410"),
            selected_folder_ids=("f-eng",),
        ),
        _encode_cursor(
            drive_id=DRIVE_ID,
            delta_link=fake.delta_url("expired-400"),
            selected_folder_ids=("f-eng",),
        ),
        _encode_cursor(
            drive_id=DRIVE_ID,
            delta_link=fake.delta_url("tok-1"),
            selected_folder_ids=("f-other",),  # selection changed!
        ),
    ]
    async with _guarded_client(fake) as http:
        for bad in bad_cursors:
            with pytest.raises(CursorExpiredError):
                await _drain(
                    CONNECTOR.fetch_changes(
                        src, bad, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
                    )
                )


async def test_delta_transient_500_is_connector_error_not_cursor_expired() -> None:
    fake = FakeOneDrive()
    cursor = _encode_cursor(
        drive_id=DRIVE_ID,
        delta_link=fake.delta_url("fault-500"),
        selected_folder_ids=("f-eng",),
    )
    async with _guarded_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(mode="selected", folder_ids=["f-eng"]),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )
        assert not isinstance(exc_info.value, CursorExpiredError)
        assert exc_info.value.code == "onedrive_api_error"


async def test_rate_limit_429_retries_then_succeeds_and_fails_when_exhausted() -> None:
    fake = FakeOneDrive()
    fake.add_folder("f-eng", name="Engineering")
    fake.add_file("d-1", name="Doc.md", parent_id="f-eng", content=b"hello")
    fake.rate_limit_once_paths.add(f"/v1.0/drives/{DRIVE_ID}/items/d-1/permissions")

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(mode="selected", folder_ids=["f-eng"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )
        assert len(result.docs) == 1

        fake.rate_limit_always_paths.add(f"/v1.0/drives/{DRIVE_ID}/root/delta")
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.sync(
                _source(mode="selected", folder_ids=["f-eng"]),
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        assert exc_info.value.code == "onedrive_rate_limited"


# =============================================================================
# Negative security tests: INV-1, INV-2, INV-4, SSRF/host pinning
# =============================================================================


async def test_inv1_cross_tenant_isolation_never_leaks_principals() -> None:
    """Tenant B's context never admits Tenant A's users for the same OneDrive item."""
    tenant_b_ctx = AclMappingContext(
        email_to_user_id={"bob-b@other-tenant.test": TENANT_B_USER_ID},
        evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
    )
    raw = {"permissions": [user_perm("alice@acme.test")]}
    assert map_acl(raw, DEFAULT_CTX) == frozenset({f"user:{ALICE_ID}"})
    assert map_acl(raw, tenant_b_ctx) == frozenset()


def test_inv2_acl_scim_group_mapping_and_fail_closed_edge_cases() -> None:
    # SCIM-synced external group resolves to group:<uuid>
    group_raw = {
        "permissions": [
            {
                "roles": ["read"],
                "grantedToV2": {"group": {"id": "grp-eng-oid", "email": "eng@acme.test"}},
            }
        ]
    }
    assert map_acl(group_raw, SCIM_GROUP_CTX) == frozenset({f"group:{ENG_GROUP_ID}"})
    # Without SCIM sync in context, same group fails closed
    assert map_acl(group_raw, DEFAULT_CTX) == frozenset()

    # Legacy grantedTo + siteUser supported
    legacy_raw = {
        "permissions": [
            {"roles": ["write"], "grantedTo": {"user": {"email": "alice@acme.test"}}},
            {"roles": ["owner"], "grantedToV2": {"siteUser": {"email": "bob@acme.test"}}},
        ]
    }
    assert map_acl(legacy_raw, DEFAULT_CTX) == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})

    # Unknown role, password link, org link, expiry, view -> all fail closed
    for denied in (
        {"permissions": [user_perm("alice@acme.test", roles=["read", "futureRole"])]},
        {"permissions": [{"roles": ["read"], "link": {"type": "view", "scope": "organization"}}]},
        {
            "permissions": [
                {
                    "roles": ["read"],
                    "hasPassword": True,
                    "link": {"type": "view", "scope": "anonymous"},
                }
            ]
        },
        {"permissions": [user_perm("alice@acme.test", expirationDateTime=None)]},
        {"permissions": [user_perm("alice@acme.test", expirationTime="")]},
        {"permissions": [user_perm("alice@acme.test", view=None)]},
    ):
        assert map_acl(denied, DEFAULT_CTX) == frozenset()

    assert CONTENT_READ_ROLES == frozenset({"owner", "write", "read"})


async def test_inv2_unprovable_ancestry_in_delta_marks_incomplete() -> None:
    fake = FakeOneDrive()
    fake.add_folder("f-eng", name="Engineering")
    orphan_file = fake.add_file(
        "d-orphan", name="Orphan.md", parent_id="f-unreadable", content=b"mystery"
    )
    fake.fail_items.add("f-unreadable")
    fake.set_delta_page("tok-unp", items=[orphan_file], delta_link=fake.delta_url("tok-unp-next"))
    cursor = _encode_cursor(
        drive_id=DRIVE_ID,
        delta_link=fake.delta_url("tok-unp"),
        selected_folder_ids=("f-eng",),
    )

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(mode="selected", folder_ids=["f-eng"]),
                cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )
    assert pages[0].integrity == PageIntegrity.INCOMPLETE
    assert pages[0].upserts == ()
    assert pages[0].deleted_external_ids == frozenset()


async def test_inv4_revoked_token_fails_closed_across_sync_and_delta() -> None:
    fake = FakeOneDrive()
    fake.add_folder("f-eng", name="Engineering")
    fake.add_file("d-1", name="Doc.md", parent_id="f-eng", content=b"secret")
    fake.fail_permissions_of["d-1"] = 401

    async with _guarded_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.sync(
                _source(mode="selected", folder_ids=["f-eng"]),
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        assert exc_info.value.code == "onedrive_auth_error"

        cursor = _encode_cursor(
            drive_id=DRIVE_ID,
            delta_link=fake.delta_url("auth-401"),
            selected_folder_ids=("f-eng",),
        )
        with pytest.raises(ConnectorError) as delta_exc:
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(mode="selected", folder_ids=["f-eng"]),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )
        assert delta_exc.value.code == "onedrive_auth_error"


def test_ssrf_validate_graph_url_blocks_off_host_and_userinfo_smuggling() -> None:
    valid = f"{GRAPH_API_BASE}/drives/{DRIVE_ID}/root/delta?token=abc"
    assert validate_graph_url(valid) == valid

    for evil in (
        "http://graph.microsoft.com/v1.0/me",
        "https://evil.example/v1.0/me",
        "https://169.254.169.254/v1.0/latest/meta-data",
        "https://graph.microsoft.com@evil.example/v1.0/me",
        "https://graph.microsoft.com:8443/v1.0/me",
        "https://graph.microsoft.com/beta/me",
    ):
        with pytest.raises(ConnectorError) as exc_info:
            validate_graph_url(evil, as_cursor=False)
        assert exc_info.value.code == "onedrive_api_error"
        with pytest.raises(CursorExpiredError):
            validate_graph_url(evil, as_cursor=True)


async def test_ssrf_never_dials_unpinned_microsoft_graph_download_url() -> None:
    fake = FakeOneDrive()
    fake.add_folder("f-eng", name="Engineering")
    fake.add_file(
        "d-1",
        name="Doc.md",
        parent_id="f-eng",
        content=b"safe body",
        download_url="http://169.254.169.254/latest/meta-data/iam/security-credentials/",
    )

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(mode="selected", folder_ids=["f-eng"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )
    assert len(result.docs) == 1
    assert result.docs[0].text == "safe body"
    assert all(req.url.host == "graph.microsoft.com" for req in fake.requests)


async def test_cascade_budget_exhaustion_marks_incomplete() -> None:
    fake = FakeOneDrive()
    fake.add_folder("f-eng", name="Engineering")
    sub = fake.add_folder("f-sub", name="Sub", parent_id="f-eng")
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fake.add_file(f"bulk-{idx}", name=f"Doc-{idx}.md", parent_id="f-sub", content=b"x")
    fake.set_delta_page("tok-bulk", items=[sub], delta_link=fake.delta_url("tok-bulk-next"))
    cursor = _encode_cursor(
        drive_id=DRIVE_ID,
        delta_link=fake.delta_url("tok-bulk"),
        selected_folder_ids=("f-eng",),
    )

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(mode="selected", folder_ids=["f-eng"]),
                cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )
    assert pages[0].integrity == PageIntegrity.INCOMPLETE
    assert _folder_scope_id(DRIVE_ID, "f-sub") in pages[0].stale_scope_ids
