"""Offline unit & negative tests for the Dropbox Business connector (issue #1156).

Exercises ``app.connectors.dropbox`` through the framework's **real**
authenticated, egress-guarded client (:func:`build_authenticated_client`) over a
hermetic :class:`httpx.MockTransport` double (zero network/DNS). Covers:

* config validation & normalisation (``INV-8``);
* OAuth 2.0 spec & pinned egress allowlist;
* identity & health probes;
* full ``sync()`` (baseline cursor captured *before* enumeration, team folders /
  ``Dropbox-API-Path-Root``, text/HTML/binary files, Dropbox Paper exports,
  deep-link URLs, size caps, unsupported-file skips, pagination);
* incremental ``fetch_changes()`` (multi-page cursor replay, deleted-entry
  reconciliation, HTTP 409 ``reset`` / HTTP 410 / malformed cursor →
  :class:`CursorExpiredError`, transient 500 → :class:`ConnectorError`,
  HTTP 429 ``Retry-After`` backoff, shared-folder membership cascades,
  enumeration failure / budget exhaustion / missing metadata →
  ``PageIntegrity.INCOMPLETE``);
* ACL mirroring & negative proofs (``INV-1``, ``INV-2``): shared-folder
  member/owner allow-list, unexpanded groups, public/shared links, domain/team
  shares, pending invitees, expiring/revoked/metadata-only entries, direct-only
  reduction, cross-tenant isolation, and structural ``acl_enforced`` presence.
"""

from __future__ import annotations

import json
import posixpath
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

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
    SourceAcl,
    SyncPage,
)
from app.connectors.dropbox import CONNECTOR, DropboxConnector
from app.connectors.dropbox.connector import (
    _CASCADE_REFETCH_BUDGET,
    _decode_cursor,
    _encode_cursor,
)
from app.connectors.oauth import EgressNotAllowedError, build_authenticated_client
from app.domain.entities import Source, SourceStatus

_ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
_BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
_TENANT_B_USER_ID = uuid.UUID("99999999-9999-4999-8999-999999999999")

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": _ALICE_ID,
        "bob@acme.test": _BOB_ID,
    },
    evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
)


def _source(config: dict[str, object] | None = None) -> Source:
    now = datetime.now(UTC)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=_ALICE_ID,
        type="dropbox",
        config=config if config is not None else {"path": ""},
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


async def _drain(it: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in it]


class FakeDropbox:
    """Hermetic Dropbox HTTP API v2 test double."""

    def __init__(self) -> None:
        self.account_email: str | None = "alice@acme.test"
        self.email_verified: bool = True
        self.entries: list[dict[str, Any]] = []
        self.downloads: dict[str, bytes] = {}
        self.exports: dict[str, bytes] = {}
        self.download_headers: dict[str, dict[str, str]] = {}
        self.folder_members: dict[str, dict[str, Any]] = {}
        self.file_members: dict[str, dict[str, Any]] = {}
        self.continue_pages: dict[str, dict[str, Any]] = {}
        self.reset_cursors: set[str] = set()
        self.http_410_cursors: set[str] = set()
        self.fault_cursors: set[str] = set()
        self.fail_list_folder_paths: set[str] = set()
        self.fail_folder_members: set[str] = set()
        self.fail_file_members: set[str] = set()
        self.fail_account: bool = False
        self.rate_limit_once_paths: set[str] = set()
        self.rate_limit_always_paths: set[str] = set()
        self.latest_cursor: str = "dbx-baseline-0"
        self.list_folder_page_size: int | None = None
        self.call_log: list[tuple[str, dict[str, str], dict[str, Any] | None]] = []

    def add_shared_folder(
        self,
        sf_id: str,
        path_display: str,
        *,
        users: list[dict[str, Any]] | None = None,
        groups: list[dict[str, Any]] | None = None,
        invitees: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        path_lower = path_display.lower()
        name = posixpath.basename(path_display)
        entry: dict[str, Any] = {
            ".tag": "folder",
            "id": f"id:folder-{sf_id}",
            "name": name,
            "path_lower": path_lower,
            "path_display": path_display,
            "sharing_info": {"shared_folder_id": sf_id, "read_only": False},
        }
        self.entries.append(entry)
        self.set_folder_members(sf_id, users=users, groups=groups, invitees=invitees)
        return entry

    def set_folder_members(
        self,
        sf_id: str,
        *,
        users: list[dict[str, Any]] | None = None,
        groups: list[dict[str, Any]] | None = None,
        invitees: list[dict[str, Any]] | None = None,
    ) -> None:
        self.folder_members[sf_id] = {
            "users": [
                {
                    "access_type": {".tag": u.get("role", "viewer")},
                    "user": {"email": u["email"]},
                    "is_inherited": bool(u.get("inherited", False)),
                    **{k: v for k, v in u.items() if k not in {"email", "role", "inherited"}},
                }
                for u in (users or [])
            ],
            "groups": [
                {
                    "access_type": {".tag": g.get("role", "viewer")},
                    "group": {
                        "group_id": g.get("group_id", "g:1"),
                        "group_name": g.get("group_name", "Team"),
                    },
                    "is_inherited": bool(g.get("inherited", False)),
                }
                for g in (groups or [])
            ],
            "invitees": [
                {
                    "access_type": {".tag": i.get("role", "viewer")},
                    "invitee": {".tag": "email", "email": i["email"]},
                    "is_inherited": bool(i.get("inherited", False)),
                }
                for i in (invitees or [])
            ],
        }

    def add_file(
        self,
        path_display: str,
        content: bytes,
        *,
        file_id: str | None = None,
        parent_shared_folder_id: str | None = None,
        has_explicit_shared_members: bool = False,
        server_modified: str = "2026-07-20T10:00:00Z",
        size: int | None = None,
        is_downloadable: bool = True,
        export_as: str | None = None,
        preview_url: str | None = None,
        no_access: bool = False,
        traverse_only: bool = False,
    ) -> dict[str, Any]:
        path_lower = path_display.lower()
        name = posixpath.basename(path_display)
        resolved_id = file_id or f"id:{path_lower}"
        sharing_info: dict[str, Any] = {"read_only": False}
        if parent_shared_folder_id:
            sharing_info["parent_shared_folder_id"] = parent_shared_folder_id
        if no_access:
            sharing_info["no_access"] = True
        if traverse_only:
            sharing_info["traverse_only"] = True

        entry: dict[str, Any] = {
            ".tag": "file",
            "id": resolved_id,
            "name": name,
            "path_lower": path_lower,
            "path_display": path_display,
            "server_modified": server_modified,
            "is_downloadable": is_downloadable,
            "has_explicit_shared_members": has_explicit_shared_members,
        }
        if size is not None:
            entry["size"] = size
        elif is_downloadable:
            entry["size"] = len(content)
        if parent_shared_folder_id or no_access or traverse_only:
            entry["sharing_info"] = sharing_info
        if export_as is not None:
            entry["export_info"] = {"export_as": export_as}
        if preview_url is not None:
            entry["preview_url"] = preview_url

        self.entries.append(entry)
        if is_downloadable and not name.lower().endswith(".paper"):
            self.downloads[resolved_id] = content
            self.downloads[path_lower] = content
        else:
            self.exports[resolved_id] = content
            self.exports[path_lower] = content
        return entry

    def _entries_for_path(self, path: str) -> list[dict[str, Any]]:
        if not path:
            return list(self.entries)
        prefix = path.lower().rstrip("/") + "/"
        target = path.lower().rstrip("/")
        return [
            e
            for e in self.entries
            if isinstance(e.get("path_lower"), str)
            and (e["path_lower"] == target or e["path_lower"].startswith(prefix))
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        headers_lower = {k.lower(): v for k, v in request.headers.items()}
        body: dict[str, Any] | None = None
        if request.content:
            try:
                parsed = json.loads(request.content.decode("utf-8"))
                if isinstance(parsed, dict):
                    body = parsed
            except ValueError:
                body = None
        self.call_log.append((path, headers_lower, body))

        if path in self.rate_limit_always_paths:
            return httpx.Response(
                429, headers={"Retry-After": "0"}, json={"error_summary": "too_many_requests"}
            )
        if path in self.rate_limit_once_paths:
            self.rate_limit_once_paths.remove(path)
            return httpx.Response(
                429, headers={"Retry-After": "0"}, json={"error_summary": "too_many_requests"}
            )

        if path == "/2/users/get_current_account":
            if self.fail_account:
                return httpx.Response(500, json={"error_summary": "internal_error"})
            return self._json(
                {
                    "account_id": "dbid:AAH4f99T0taONIb-OurWxbNQ6ywGRopQngc",
                    "email": self.account_email,
                    "email_verified": self.email_verified,
                }
            )

        if path == "/2/files/list_folder/get_latest_cursor":
            return self._json({"cursor": self.latest_cursor})

        if path == "/2/files/list_folder":
            req_path = str((body or {}).get("path", "")).lower()
            if req_path in self.fail_list_folder_paths:
                return httpx.Response(500, json={"error_summary": "list_folder_failed"})
            matched = self._entries_for_path(req_path)
            if self.list_folder_page_size and len(matched) > self.list_folder_page_size:
                page1 = matched[: self.list_folder_page_size]
                rest = matched[self.list_folder_page_size :]
                self.continue_pages["__list_page_2__"] = {
                    "entries": rest,
                    "cursor": self.latest_cursor,
                    "has_more": False,
                }
                return self._json({"entries": page1, "cursor": "__list_page_2__", "has_more": True})
            return self._json({"entries": matched, "cursor": self.latest_cursor, "has_more": False})

        if path == "/2/files/list_folder/continue":
            token = str((body or {}).get("cursor", ""))
            if token in self.reset_cursors:
                return httpx.Response(
                    409,
                    json={"error_summary": "reset/...", "error": {".tag": "reset"}},
                )
            if token in self.http_410_cursors:
                return httpx.Response(410, json={"error_summary": "gone"})
            if token in self.fault_cursors:
                return httpx.Response(500, json={"error_summary": "transient_failure"})
            page = self.continue_pages.get(token)
            if page is None:
                return self._json({"entries": [], "cursor": f"{token}-next", "has_more": False})
            return self._json(page)

        if path == "/2/sharing/list_folder_members":
            sf_id = str((body or {}).get("shared_folder_id", ""))
            if sf_id in self.fail_folder_members:
                return httpx.Response(500, json={"error_summary": "members_unavailable"})
            data = self.folder_members.get(sf_id, {"users": [], "groups": [], "invitees": []})
            return self._json(data)

        if path == "/2/sharing/list_folder_members/continue":
            token = str((body or {}).get("cursor", ""))
            return self._json(
                self.folder_members.get(token, {"users": [], "groups": [], "invitees": []})
            )

        if path == "/2/sharing/list_file_members":
            file_id = str((body or {}).get("file", ""))
            if file_id in self.fail_file_members:
                return httpx.Response(500, json={"error_summary": "file_members_unavailable"})
            data = self.file_members.get(file_id, {"users": [], "groups": [], "invitees": []})
            return self._json(data)

        if path == "/2/files/download":
            arg = json.loads(request.headers.get("Dropbox-API-Arg", "{}"))
            target = str(arg.get("path", ""))
            if target not in self.downloads:
                return httpx.Response(409, json={"error_summary": "path/not_found"})
            extra_headers = self.download_headers.get(target, {})
            return httpx.Response(200, content=self.downloads[target], headers=extra_headers)

        if path == "/2/files/export":
            arg = json.loads(request.headers.get("Dropbox-API-Arg", "{}"))
            target = str(arg.get("path", ""))
            if target not in self.exports:
                return httpx.Response(409, json={"error_summary": "path/not_found"})
            return httpx.Response(200, content=self.exports[target])

        return httpx.Response(404, json={"error_summary": f"unrouted:{path}"})

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


@asynccontextmanager
async def _guarded_client(
    fake: FakeDropbox, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "162.125.1.18")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
    client = build_authenticated_client(
        CONNECTOR.oauth_spec(),
        access_token="dropbox-test-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield client
    finally:
        await client.aclose()


# --- config validation & OAuth spec ------------------------------------------


def test_validate_config_normalizes_valid_inputs() -> None:
    assert CONNECTOR.validate_config({"path": ""}) == {
        "path": "",
        "include_paper": True,
        "include_shared_folders": True,
    }
    assert CONNECTOR.validate_config({"path": "/"}) == {
        "path": "",
        "include_paper": True,
        "include_shared_folders": True,
    }
    assert CONNECTOR.validate_config(
        {
            "path": "/Team/Engineering/",
            "namespace_id": "ns_12345-abc",
            "include_paper": False,
            "include_shared_folders": False,
        }
    ) == {
        "path": "/Team/Engineering",
        "namespace_id": "ns_12345-abc",
        "include_paper": False,
        "include_shared_folders": False,
    }


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"path": 42},
        {"path": "Engineering"},
        {"path": "/Engineering/../Secrets"},
        {"path": "/Engineering//Sub"},
        {"path": "/Engineering?foo=bar"},
        {"path": "/Engineering\x00"},
        {"path": "", "namespace_id": "../evil"},
        {"path": "", "namespace_id": ""},
        {"path": "", "include_paper": "true"},
        {"path": "", "include_shared_folders": 1},
        {"path": "", "unexpected_key": True},
    ],
)
def test_validate_config_rejects_malformed_inputs(bad: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad)
    assert exc_info.value.code == "invalid_config"


def test_oauth_spec_pins_dropbox_endpoints_and_hosts() -> None:
    spec = DropboxConnector.oauth_spec()
    assert spec.authorize_url == "https://www.dropbox.com/oauth2/authorize"
    assert spec.token_url == "https://api.dropboxapi.com/oauth2/token"
    assert spec.allowed_hosts == (
        "www.dropbox.com",
        "api.dropboxapi.com",
        "content.dropboxapi.com",
    )
    assert spec.extra_authorize_params == {"token_access_type": "offline"}
    assert "files.content.read" in spec.scopes
    assert "sharing.read" in spec.scopes


async def test_guarded_client_blocks_off_allowlist_host(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDropbox()
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(EgressNotAllowedError):
            await http.post("https://evil.example.com/2/files/list_folder")


# --- identity & health -------------------------------------------------------


async def test_health_and_account_email(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDropbox()
    async with _guarded_client(fake, monkeypatch) as http:
        assert await CONNECTOR.fetch_account_email(http) == "alice@acme.test"
        health = await CONNECTOR.health(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert health.healthy is True
        assert health.detail == "alice@acme.test"

        fake.email_verified = False
        assert await CONNECTOR.fetch_account_email(http) is None

        fake.fail_account = True
        unhealthy = await CONNECTOR.health(
            _source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        )
        assert unhealthy.healthy is False
        assert unhealthy.detail == "ConnectorError"


# --- full sync ---------------------------------------------------------------


async def test_full_sync_captures_baseline_before_enumeration_and_handles_all_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeDropbox()
    fake.latest_cursor = "dbx-pre-enum-cursor"
    fake.add_shared_folder(
        "sf-eng",
        "/Engineering",
        users=[
            {"email": "alice@acme.test", "role": "owner"},
            {"email": "bob@acme.test", "role": "viewer"},
        ],
        groups=[{"group_id": "g:eng", "group_name": "Eng", "role": "editor"}],
        invitees=[{"email": "pending@acme.test", "role": "viewer"}],
    )
    fake.add_file(
        "/Engineering/Spec.md",
        b"# Architecture\nDropbox sync.",
        parent_shared_folder_id="sf-eng",
    )
    fake.add_file(
        "/Engineering/Design.paper",
        b"<h1>Design</h1><p>Paper content.</p>",
        parent_shared_folder_id="sf-eng",
        is_downloadable=False,
        export_as="html",
    )
    fake.add_file(
        "/Engineering/Report.pdf",
        b"%PDF-1.7 binary bytes",
        parent_shared_folder_id="sf-eng",
    )
    fake.add_file(
        "/Engineering/Logo.png",
        b"\x89PNG unsupported",
        parent_shared_folder_id="sf-eng",
    )
    fake.add_file(
        "/Private/Notes.txt",
        b"Personal notes.",
    )

    src = _source({"path": "", "namespace_id": "ns_team_42"})
    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    # Baseline cursor must be captured BEFORE list_folder enumeration (ADR-0019 §3).
    called_endpoints = [entry[0] for entry in fake.call_log]
    assert called_endpoints.index(
        "/2/files/list_folder/get_latest_cursor"
    ) < called_endpoints.index("/2/files/list_folder")
    # Team namespace header must be attached to list_folder & content requests.
    list_headers = next(h for ep, h, _ in fake.call_log if ep == "/2/files/list_folder")
    assert json.loads(list_headers["dropbox-api-path-root"]) == {
        ".tag": "namespace_id",
        "namespace_id": "ns_team_42",
    }

    assert result.skipped_count == 1  # Logo.png skipped
    assert result.baseline_cursor is not None
    raw_cursor, sf_hashes, sf_paths = _decode_cursor(result.baseline_cursor)
    assert raw_cursor == "dbx-pre-enum-cursor"
    assert sf_paths == {"sf-eng": "/engineering"}
    assert "sf-eng" in sf_hashes

    by_title = {doc.title: doc for doc in result.docs}
    assert set(by_title) == {"Spec.md", "Design.paper", "Report.pdf", "Notes.txt"}

    # Shared folder markdown file: Alice + Bob attested, group + invitee fail closed.
    spec = by_title["Spec.md"]
    assert spec.text == "# Architecture\nDropbox sync."
    assert spec.mime_type == "text/markdown"
    assert spec.url == "https://www.dropbox.com/home/Engineering?preview=Spec.md"
    assert spec.external_id == "dropbox:ns_team_42:/engineering/spec.md"
    assert spec.acl == SourceAcl(
        principals=frozenset({f"user:{_ALICE_ID}", f"user:{_BOB_ID}"}),
        scope_ids=frozenset({"path:/engineering", "shared_folder:sf-eng"}),
    )

    # Paper HTML export extracted cleanly.
    paper = by_title["Design.paper"]
    assert "# Design" in paper.text
    assert "Paper content." in paper.text
    assert "<h1>" not in paper.text
    assert paper.mime_type == "text/plain"

    # Binary PDF passed through on FetchedDoc.data.
    pdf = by_title["Report.pdf"]
    assert pdf.data == b"%PDF-1.7 binary bytes"
    assert pdf.text == ""
    assert pdf.mime_type == "application/pdf"

    # Private file gets owner-only ACL (Alice only, NOT Bob).
    notes = by_title["Notes.txt"]
    assert notes.acl == SourceAcl(
        principals=frozenset({f"user:{_ALICE_ID}"}),
        scope_ids=frozenset({"path:/private"}),
    )


async def test_full_sync_enforces_byte_cap_and_pagination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "dropbox_fetch_max_bytes", 16)
    fake = FakeDropbox()
    fake.list_folder_page_size = 2
    fake.add_file("/small.txt", b"ok")
    fake.add_file("/declared-big.txt", b"x" * 32, size=32)
    # Streaming cap catches files whose metadata omits size.
    fake.add_file("/stream-big.txt", b"y" * 32, size=10)

    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert [d.title for d in result.docs] == ["small.txt"]
    assert result.skipped_count == 2


async def test_full_sync_skips_file_when_acl_fetch_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeDropbox()
    fake.add_shared_folder("sf-broken", "/Broken")
    fake.fail_folder_members.add("sf-broken")
    fake.add_file("/Broken/Secret.md", b"top secret", parent_shared_folder_id="sf-broken")

    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert result.docs == ()
    assert result.skipped_count == 1


# --- incremental sync --------------------------------------------------------


async def test_fetch_changes_multipage_upserts_and_deletions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeDropbox()
    fake.add_shared_folder(
        "sf-eng",
        "/Engineering",
        users=[{"email": "alice@acme.test", "role": "editor"}],
    )
    doc_v2 = fake.add_file(
        "/Engineering/Spec.md",
        b"Updated spec v2",
        parent_shared_folder_id="sf-eng",
    )
    fake.continue_pages["c-0"] = {
        "entries": [doc_v2],
        "cursor": "c-1",
        "has_more": True,
    }
    fake.continue_pages["c-1"] = {
        "entries": [
            {
                ".tag": "deleted",
                "name": "Retired.md",
                "path_lower": "/engineering/retired.md",
                "path_display": "/Engineering/Retired.md",
            }
        ],
        "cursor": "c-2",
        "has_more": False,
    }

    # Pre-seed cursor with the matching shared-folder hash so no extra cascade triggers.
    async with _guarded_client(fake, monkeypatch) as http:
        initial = await CONNECTOR.sync(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert initial.baseline_cursor is not None
        _, sf_hashes, sf_paths = _decode_cursor(initial.baseline_cursor)
        start_cursor = _encode_cursor(
            dropbox_cursor="c-0",
            shared_folder_hashes=sf_hashes,
            shared_folder_paths=sf_paths,
        )
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(),
                start_cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 2
    assert pages[0].integrity is PageIntegrity.COMPLETE
    assert [d.title for d in pages[0].upserts] == ["Spec.md"]
    assert _decode_cursor(pages[0].next_cursor)[0] == "c-1"

    assert pages[1].integrity is PageIntegrity.COMPLETE
    assert pages[1].deleted_external_ids == frozenset({"dropbox:/engineering/retired.md"})
    assert "path:/engineering/retired.md" in pages[1].stale_scope_ids
    assert _decode_cursor(pages[1].next_cursor)[0] == "c-2"


@pytest.mark.parametrize(
    "cursor_mode",
    ["reset_409", "gone_410", "bad_json", "bad_version"],
)
async def test_fetch_changes_cursor_reset_raises_cursor_expired_before_yield(
    cursor_mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeDropbox()
    fake.reset_cursors.add("c-reset")
    fake.http_410_cursors.add("c-410")

    if cursor_mode == "reset_409":
        cursor = _encode_cursor(
            dropbox_cursor="c-reset", shared_folder_hashes={}, shared_folder_paths={}
        )
    elif cursor_mode == "gone_410":
        cursor = _encode_cursor(
            dropbox_cursor="c-410", shared_folder_hashes={}, shared_folder_paths={}
        )
    elif cursor_mode == "bad_json":
        cursor = "not-json"
    else:
        cursor = json.dumps({"v": 999, "dropbox_cursor": "c-0"})

    yielded: list[SyncPage] = []
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(CursorExpiredError):
            async for page in CONNECTOR.fetch_changes(
                _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            ):
                yielded.append(page)
    assert yielded == []


async def test_fetch_changes_transient_500_raises_connector_error_not_cursor_expired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeDropbox()
    fake.fault_cursors.add("c-boom")
    cursor = _encode_cursor(
        dropbox_cursor="c-boom", shared_folder_hashes={}, shared_folder_paths={}
    )
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(), cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
                )
            )
    assert not isinstance(exc_info.value, CursorExpiredError)
    assert exc_info.value.code == "dropbox_api_error"


async def test_rate_limit_429_retries_and_exhaustion_is_typed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeDropbox()
    fake.add_file("/ok.txt", b"hello")
    fake.rate_limit_once_paths.add("/2/files/list_folder")

    async with _guarded_client(fake, monkeypatch) as http:
        res = await CONNECTOR.sync(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert [d.title for d in res.docs] == ["ok.txt"]

        fake.rate_limit_always_paths.add("/2/files/list_folder/get_latest_cursor")
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.sync(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert exc_info.value.code == "dropbox_rate_limited"


async def test_shared_folder_silent_membership_revocation_cascades_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Revoking Bob from a shared folder cascades even with zero file edits (INV-2)."""
    fake = FakeDropbox()
    fake.add_shared_folder(
        "sf-finance",
        "/Finance",
        users=[
            {"email": "alice@acme.test", "role": "owner"},
            {"email": "bob@acme.test", "role": "viewer"},
        ],
    )
    fake.add_file("/Finance/Budget.md", b"Q4 Budget", parent_shared_folder_id="sf-finance")

    async with _guarded_client(fake, monkeypatch) as http:
        initial = await CONNECTOR.sync(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert initial.docs[0].acl is not None
        assert f"user:{_BOB_ID}" in initial.docs[0].acl.principals
        assert initial.baseline_cursor is not None

        # Revoke Bob from sf-finance in Dropbox; no file change event emitted.
        fake.set_folder_members("sf-finance", users=[{"email": "alice@acme.test", "role": "owner"}])

        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(),
                initial.baseline_cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert "shared_folder:sf-finance" in page.stale_scope_ids
    assert len(page.upserts) == 1
    assert page.upserts[0].acl is not None
    assert page.upserts[0].acl.principals == frozenset({f"user:{_ALICE_ID}"})
    assert f"user:{_BOB_ID}" not in page.upserts[0].acl.principals


async def test_cascade_enumeration_failure_and_budget_exhaustion_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeDropbox()
    fake.add_shared_folder(
        "sf-big",
        "/Big",
        users=[{"email": "alice@acme.test", "role": "editor"}],
    )
    for idx in range(_CASCADE_REFETCH_BUDGET + 2):
        fake.add_file(f"/Big/file-{idx}.md", b"body", parent_shared_folder_id="sf-big")

    stale_cursor = _encode_cursor(
        dropbox_cursor="c-0",
        shared_folder_hashes={"sf-big": "old-hash"},
        shared_folder_paths={"sf-big": "/big"},
    )
    async with _guarded_client(fake, monkeypatch) as http:
        pages_budget = await _drain(
            CONNECTOR.fetch_changes(
                _source(), stale_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
        assert pages_budget[0].integrity is PageIntegrity.INCOMPLETE
        assert "shared_folder:sf-big" in pages_budget[0].stale_scope_ids
        # Hash must NOT advance on an incomplete cascade so the next run retries.
        assert _decode_cursor(pages_budget[0].next_cursor)[1]["sf-big"] == "old-hash"

        fake.fail_list_folder_paths.add("/big")
        pages_enum_err = await _drain(
            CONNECTOR.fetch_changes(
                _source(), stale_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
        assert pages_enum_err[0].integrity is PageIntegrity.INCOMPLETE
        assert "shared_folder:sf-big" in pages_enum_err[0].stale_scope_ids


# --- ACL negative tests (INV-1, INV-2) ---------------------------------------


def test_acl_negative_cross_tenant_and_fail_closed_rules() -> None:
    """INV-1 (cross-tenant) + INV-2 (groups, public links, domains, invitees)."""
    tenant_a_ctx = AclMappingContext(
        email_to_user_id={"alice@tenant-a.test": _ALICE_ID},
        evaluated_at=datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
    )

    # Cross-tenant user email is absent from Tenant A's attested snapshot -> denied (INV-1).
    cross_tenant_raw = {
        "permissions": [
            {"type": "user", "role": "owner", "email": "eve@tenant-b.test", "inherited": False}
        ]
    }
    assert CONNECTOR.map_acl(cross_tenant_raw, tenant_a_ctx) == frozenset()
    assert f"user:{_TENANT_B_USER_ID}" not in CONNECTOR.map_acl(cross_tenant_raw, tenant_a_ctx)

    # Unexpanded groups, public links, shared links, team/domain shares, invitees -> denied (INV-2).
    for denied_entry in (
        {"type": "group", "role": "editor", "group_id": "g:all"},
        {"type": "public_link", "role": "viewer", "url": "https://www.dropbox.com/s/xyz"},
        {"type": "shared_link", "role": "viewer"},
        {"type": "anyone", "role": "viewer", "is_public_link": True},
        {"type": "anyone", "role": "viewer", "require_password": True},
        {"type": "team", "role": "viewer", "domain": "tenant-a.test"},
        {"type": "domain", "role": "viewer", "domain": "tenant-a.test"},
        {"type": "invitee", "role": "viewer", "email": "alice@tenant-a.test"},
        {
            "type": "user",
            "role": "viewer",
            "email": "alice@tenant-a.test",
            "expires_at": "2099-01-01T00:00:00Z",
        },
        {"type": "user", "role": "viewer", "email": "alice@tenant-a.test", "view": "metadata"},
        {"type": "user", "role": "viewer", "email": "alice@tenant-a.test", "revoked": True},
    ):
        assert CONNECTOR.map_acl({"permissions": [denied_entry]}, tenant_a_ctx) == frozenset()

    # Attested Tenant A user is admitted.
    assert CONNECTOR.map_acl(
        {
            "permissions": [
                {"type": "user", "role": "viewer_no_comment", "email": "ALICE@TENANT-A.TEST"}
            ]
        },
        tenant_a_ctx,
    ) == frozenset({f"user:{_ALICE_ID}"})
