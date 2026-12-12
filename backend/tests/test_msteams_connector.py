"""Offline tests for the Microsoft Teams connector (Issue #1149, ADR-0019).

Covers:
* auto-discovery registration, Microsoft Entra ID OAuth 2.0 spec & pinned egress
  (``login.microsoftonline.com``, ``graph.microsoft.com``);
* config validation (INV-8);
* Teams HTML/text message extraction & thread reply grouping with Teams webUrl
  deep links;
* full sync (teams, standard/private/shared channels, channel allowlist,
  include_private_channels / include_replies / include_files toggles, supported/
  unsupported/oversize files, bounded 429 retry, fail-closed ACL skip when
  private channel membership fetch fails);
* incremental Graph delta sync (deltaLink advancement, deleted messages via
  ``@removed`` and ``deletedDateTime``, reply additions/deletions refreshing
  parent thread, channel deletion stale scope, membership change cascades with
  ``stale_scope_ids`` and budget-bounded re-examination, enumeration failure &
  budget exhaustion → ``PageIntegrity.INCOMPLETE``, HTTP 410 /
  ``syncStateNotFound`` / malformed / team-scope-changed / off-host cursor →
  ``CursorExpiredError``, transient 500 → ``ConnectorError``);
* pure ``map_acl`` & INV-1/INV-2 negative tests (private & shared channels
  strictly isolate from team membership and org-wide public teams, unattested/
  foreign-tenant accounts denied, revoked/expiring/metadata-only/unknown roles
  and types fail closed);
* SDK conformance kit & execution-context prohibition verification.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, unquote

import httpx
import pytest

import app.net.egress as net_egress
from app.connectors.base import (
    AclMappingContext,
    ConnectorConfigError,
    ConnectorRun,
    CursorExpiredError,
    FullSyncResult,
    PageIntegrity,
    SyncPage,
    get_fetch_changes,
    get_map_acl,
    get_oauth_spec,
)
from app.connectors.msteams import CONNECTOR, MsTeamsConnector
from app.connectors.msteams.connector import (
    _CASCADE_REFETCH_BUDGET,
    _compute_membership_hash,
    extract_message_body,
)
from app.connectors.oauth import EgressNotAllowedError, build_authenticated_client
from app.connectors.registry import get_connector, registered_types
from app.core.config import get_settings
from app.domain.entities import Source, SourceStatus
from tests.conformance import kit
from tests.conformance.prohibitions import (
    check_execution_context_prohibitions,
    connector_package_path,
)

ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
CAROL_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
FOREIGN_TENANT_USER_ID = uuid.UUID("99999999-9999-4999-8999-999999999999")

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": ALICE_ID,
        "bob@acme.test": BOB_ID,
        "carol@acme.test": CAROL_ID,
    },
    evaluated_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
)


def aad_member(
    email: str,
    *,
    roles: list[str] | None = None,
    **extra: object,
) -> dict[str, Any]:
    return {
        "@odata.type": "#microsoft.graph.aadUserConversationMember",
        "id": f"mem-{email}",
        "email": email,
        "roles": [] if roles is None else list(roles),
        **extra,
    }


class FakeMsTeams:
    """In-memory Microsoft Graph v1.0 Teams API double behind the real guarded client."""

    def __init__(self) -> None:
        self.me_mail: str | None = "admin@acme.test"
        self.me_upn: str | None = "admin@acme.test"
        self.fail_me = False
        self.teams: dict[str, dict[str, Any]] = {}
        self.team_members: dict[str, list[dict[str, Any]]] = {}
        self.channels: dict[str, list[dict[str, Any]]] = {}
        self.channel_members: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.fail_channel_members_for: set[tuple[str, str]] = set()
        self.messages: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.fail_messages_for: set[tuple[str, str]] = set()
        self.replies: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        self.files_folders: dict[tuple[str, str], dict[str, Any]] = {}
        self.drive_children: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.drive_bytes: dict[tuple[str, str], bytes] = {}
        self.drive_declared_length: dict[tuple[str, str], int] = {}
        self.delta_pages: dict[str, dict[str, Any]] = {}
        self.delta_status_by_token: dict[str, tuple[int, dict[str, Any]]] = {}
        self.rate_limit_once_paths: set[str] = set()
        self.requests: list[tuple[str, str]] = []

    def add_team(
        self,
        team_id: str,
        *,
        display_name: str = "Engineering",
        members: list[dict[str, Any]] | None = None,
    ) -> None:
        self.teams[team_id] = {"id": team_id, "displayName": display_name}
        self.team_members[team_id] = list(members or [])
        self.channels.setdefault(team_id, [])

    def add_channel(
        self,
        team_id: str,
        channel_id: str,
        *,
        display_name: str = "General",
        membership_type: str = "standard",
        members: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        ch: dict[str, Any] = {
            "id": channel_id,
            "displayName": display_name,
            "membershipType": membership_type,
            "webUrl": (
                f"https://teams.microsoft.com/l/channel/"
                f"{quote(channel_id, safe='')}/{quote(display_name, safe='')}?groupId={team_id}"
            ),
        }
        self.channels.setdefault(team_id, []).append(ch)
        self.messages.setdefault((team_id, channel_id), [])
        if members is not None:
            self.channel_members[(team_id, channel_id)] = list(members)
        return ch

    def add_message(
        self,
        team_id: str,
        channel_id: str,
        message_id: str,
        *,
        subject: str | None = None,
        body_html: str = "<p>Hello Teams</p>",
        content_type: str = "html",
        author: str = "Alice",
        created: str = "2026-07-18T10:00:00Z",
        modified: str = "2026-07-18T10:00:00Z",
        web_url: str | None = None,
        message_type: str = "message",
        deleted_at: str | None = None,
    ) -> dict[str, Any]:
        msg: dict[str, Any] = {
            "id": message_id,
            "subject": subject,
            "messageType": message_type,
            "createdDateTime": created,
            "lastModifiedDateTime": modified,
            "deletedDateTime": deleted_at,
            "from": {"user": {"displayName": author}},
            "body": {"contentType": content_type, "content": body_html},
            "webUrl": web_url
            or (
                f"https://teams.microsoft.com/l/message/"
                f"{quote(channel_id, safe='')}/{message_id}?groupId={team_id}"
            ),
        }
        self.messages.setdefault((team_id, channel_id), []).append(msg)
        return msg

    def add_reply(
        self,
        team_id: str,
        channel_id: str,
        parent_id: str,
        reply_id: str,
        *,
        body: str,
        content_type: str = "text",
        author: str = "Bob",
        created: str = "2026-07-18T10:05:00Z",
        deleted_at: str | None = None,
    ) -> dict[str, Any]:
        reply: dict[str, Any] = {
            "id": reply_id,
            "replyToId": parent_id,
            "messageType": "message",
            "createdDateTime": created,
            "lastModifiedDateTime": created,
            "deletedDateTime": deleted_at,
            "from": {"user": {"displayName": author}},
            "body": {"contentType": content_type, "content": body},
        }
        self.replies.setdefault((team_id, channel_id, parent_id), []).append(reply)
        return reply

    def add_channel_file(
        self,
        team_id: str,
        channel_id: str,
        item_id: str,
        *,
        name: str,
        mime: str,
        content: bytes,
        drive_id: str = "drive-1",
        folder_id: str = "folder-1",
        declared_size: int | None = None,
        declared_content_length: int | None = None,
    ) -> None:
        self.files_folders[(team_id, channel_id)] = {
            "id": folder_id,
            "parentReference": {"driveId": drive_id},
        }
        self.drive_children.setdefault((drive_id, folder_id), []).append(
            {
                "id": item_id,
                "name": name,
                "size": declared_size if declared_size is not None else len(content),
                "lastModifiedDateTime": "2026-07-18T10:10:00Z",
                "webUrl": f"https://acme.sharepoint.com/sites/eng/Shared%20Documents/{name}",
                "file": {"mimeType": mime},
            }
        )
        self.drive_bytes[(drive_id, item_id)] = content
        if declared_content_length is not None:
            self.drive_declared_length[(drive_id, item_id)] = declared_content_length

    def delta_url(self, team_id: str, channel_id: str, token: str) -> str:
        return (
            f"https://graph.microsoft.com/v1.0/teams/{quote(team_id, safe='')}"
            f"/channels/{quote(channel_id, safe='')}/messages/delta?$deltatoken={token}"
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = request.url.params
        self.requests.append((request.method, str(request.url)))

        for rate_path in list(self.rate_limit_once_paths):
            if path.endswith(rate_path):
                self.rate_limit_once_paths.remove(rate_path)
                return httpx.Response(429, headers={"Retry-After": "0"})

        if path == "/v1.0/me":
            if self.fail_me:
                return httpx.Response(503, json={"error": {"code": "ServiceUnavailable"}})
            payload: dict[str, Any] = {}
            if self.me_mail is not None:
                payload["mail"] = self.me_mail
            if self.me_upn is not None:
                payload["userPrincipalName"] = self.me_upn
            return self._json(payload)

        if path.startswith("/v1.0/teams/"):
            rest = path[len("/v1.0/teams/") :]
            parts = rest.split("/")
            team_id = unquote(parts[0])
            if len(parts) == 1:
                team = self.teams.get(team_id)
                if team is None:
                    return httpx.Response(404, json={"error": {"code": "NotFound"}})
                return self._json(team)
            if len(parts) == 2 and parts[1] == "members":
                return self._json({"value": self.team_members.get(team_id, [])})
            if len(parts) == 2 and parts[1] == "channels":
                return self._json({"value": self.channels.get(team_id, [])})
            if len(parts) >= 4 and parts[1] == "channels":
                channel_id = unquote(parts[2])
                sub = parts[3]
                if len(parts) == 4 and sub == "members":
                    if (team_id, channel_id) in self.fail_channel_members_for:
                        return httpx.Response(500, json={"error": {"code": "InternalServerError"}})
                    return self._json(
                        {"value": self.channel_members.get((team_id, channel_id), [])}
                    )
                if len(parts) == 5 and sub == "messages" and parts[4] == "delta":
                    token = params.get("$deltatoken") or params.get("$skiptoken") or ""
                    if token in self.delta_status_by_token:
                        status, err_body = self.delta_status_by_token[token]
                        return httpx.Response(status, json=err_body)
                    if token in self.delta_pages:
                        return self._json(self.delta_pages[token])
                    if token:
                        return self._json(
                            {
                                "value": [],
                                "@odata.deltaLink": self.delta_url(
                                    team_id, channel_id, f"{token}-next"
                                ),
                            }
                        )
                    return self._json(
                        {
                            "value": self.messages.get((team_id, channel_id), []),
                            "@odata.deltaLink": self.delta_url(
                                team_id, channel_id, f"baseline-{team_id}-{channel_id}"
                            ),
                        }
                    )
                if len(parts) == 4 and sub == "messages":
                    if (team_id, channel_id) in self.fail_messages_for:
                        return httpx.Response(500, json={"error": {"code": "InternalServerError"}})
                    return self._json({"value": self.messages.get((team_id, channel_id), [])})
                if len(parts) == 5 and sub == "messages":
                    msg_id = unquote(parts[4])
                    for msg in self.messages.get((team_id, channel_id), []):
                        if msg.get("id") == msg_id:
                            return self._json(msg)
                    return httpx.Response(404, json={"error": {"code": "NotFound"}})
                if len(parts) == 6 and sub == "messages" and parts[5] == "replies":
                    msg_id = unquote(parts[4])
                    return self._json(
                        {"value": self.replies.get((team_id, channel_id, msg_id), [])}
                    )
                if len(parts) == 4 and sub == "filesFolder":
                    folder = self.files_folders.get((team_id, channel_id))
                    if folder is None:
                        return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
                    return self._json(folder)

        if path.startswith("/v1.0/drives/"):
            rest = path[len("/v1.0/drives/") :]
            parts = rest.split("/")
            if len(parts) == 4 and parts[1] == "items" and parts[3] == "children":
                drive_id = unquote(parts[0])
                folder_id = unquote(parts[2])
                return self._json({"value": self.drive_children.get((drive_id, folder_id), [])})
            if len(parts) == 4 and parts[1] == "items" and parts[3] == "content":
                drive_id = unquote(parts[0])
                item_id = unquote(parts[2])
                data = self.drive_bytes.get((drive_id, item_id))
                if data is None:
                    return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
                headers: dict[str, str] = {}
                if (drive_id, item_id) in self.drive_declared_length:
                    headers["Content-Length"] = str(self.drive_declared_length[(drive_id, item_id)])
                return httpx.Response(200, content=data, headers=headers)

        return httpx.Response(404, json={"error": {"code": "Unrouted", "path": path}})

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


def _source(
    *,
    team_ids: list[str] | None = None,
    channel_ids: list[str] | None = None,
    include_private_channels: bool = True,
    include_files: bool = True,
    include_replies: bool = True,
) -> Source:
    now = datetime.now(UTC)
    cfg: dict[str, object] = {
        "team_ids": team_ids if team_ids is not None else ["team-1"],
        "include_private_channels": include_private_channels,
        "include_files": include_files,
        "include_replies": include_replies,
    }
    if channel_ids is not None:
        cfg["channel_ids"] = channel_ids
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=ALICE_ID,
        type="msteams",
        config=cfg,
        status=SourceStatus.READY,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


@asynccontextmanager
async def _guarded_client(fake: FakeMsTeams) -> AsyncIterator[httpx.AsyncClient]:
    spec = CONNECTOR.oauth_spec()
    client = build_authenticated_client(
        spec,
        access_token="msteams-test-access-token",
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
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "20.190.159.0")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)


# --- registration, OAuth spec & egress pinning -------------------------------


def test_msteams_auto_discovered_with_all_capabilities() -> None:
    assert "msteams" in registered_types()
    connector = get_connector("msteams")
    assert connector is CONNECTOR
    assert connector is MsTeamsConnector
    assert get_oauth_spec(connector) is not None
    assert get_fetch_changes(connector) is not None
    assert get_map_acl(connector) is not None


def test_oauth_spec_pins_microsoft_entra_and_graph_hosts() -> None:
    spec = CONNECTOR.oauth_spec()
    assert spec.authorize_url == "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
    assert spec.token_url == "https://login.microsoftonline.com/common/oauth2/v2.0/token"
    assert spec.allowed_hosts == ("login.microsoftonline.com", "graph.microsoft.com")
    assert "Team.ReadBasic.All" in spec.scopes
    assert "Channel.ReadBasic.All" in spec.scopes
    assert "ChannelMessage.Read.All" in spec.scopes
    assert "ChannelMember.Read.All" in spec.scopes
    assert "User.Read" in spec.scopes
    assert "offline_access" in spec.scopes
    # Read-only scope fence: never request write scopes.
    assert not any("Write" in scope or "ReadWrite" in scope for scope in spec.scopes)
    assert spec.client_id == get_settings().msteams_oauth_client_id
    assert spec.client_secret == get_settings().msteams_oauth_client_secret
    kit.check_oauth_spec(spec, connector_name="msteams")


@pytest.mark.asyncio
async def test_guarded_client_blocks_off_allowlist_hosts(stub_egress: None) -> None:
    fake = FakeMsTeams()
    async with _guarded_client(fake) as http:
        with pytest.raises(EgressNotAllowedError):
            await http.get("https://evil.example.com/v1.0/me")


@pytest.mark.asyncio
async def test_health_and_fetch_account_email(stub_egress: None) -> None:
    fake = FakeMsTeams()
    async with _guarded_client(fake) as http:
        assert await CONNECTOR.fetch_account_email(http) == "admin@acme.test"
        health = await CONNECTOR.health(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert health.healthy is True
        assert health.detail == "admin@acme.test"

    # Falls back to userPrincipalName when mail is absent.
    fake.me_mail = None
    fake.me_upn = "upn-admin@acme.test"
    async with _guarded_client(fake) as http:
        assert await CONNECTOR.fetch_account_email(http) == "upn-admin@acme.test"

    # Reports failure without raising.
    fake.fail_me = True
    async with _guarded_client(fake) as http:
        health = await CONNECTOR.health(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert health.healthy is False
        assert health.detail == "ConnectorError"


# --- config validation (INV-8) -----------------------------------------------


@pytest.mark.parametrize(
    "bad_config",
    [
        {},
        {"team_ids": []},
        {"team_ids": "team-1"},
        {"team_ids": [123]},
        {"team_ids": ["../escape"]},
        {"team_ids": ["team 1"]},
        {"team_ids": ["team-1"], "channel_ids": []},
        {"team_ids": ["team-1"], "channel_ids": ["bad/channel"]},
        {"team_ids": ["team-1"], "include_private_channels": "yes"},
        {"team_ids": ["team-1"], "include_files": 1},
        {"team_ids": ["team-1"], "include_replies": "no"},
        {"team_ids": ["team-1"], "extra_unknown": True},
    ],
)
def test_validate_config_rejects_invalid_inputs(bad_config: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad_config)
    assert exc_info.value.code == "invalid_config"


def test_validate_config_normalizes_and_deduplicates() -> None:
    out = CONNECTOR.validate_config(
        {
            "team_ids": [" team-1 ", "team-2", "team-1"],
            "channel_ids": ["19:abc@thread.tacv2", "19:abc@thread.tacv2"],
            "include_private_channels": False,
            "include_files": False,
            "include_replies": True,
            "collection_id": str(uuid.uuid4()),
        }
    )
    assert out == {
        "team_ids": ["team-1", "team-2"],
        "channel_ids": ["19:abc@thread.tacv2"],
        "include_private_channels": False,
        "include_files": False,
        "include_replies": True,
    }


# --- HTML message body extraction --------------------------------------------


def test_extract_message_body_strips_scripts_and_preserves_structure() -> None:
    html = (
        "<h2>Sprint Plan</h2>"
        "<p>Ship <b>Teams</b> connector.</p>"
        "<ul><li>Delta sync</li><li>Private ACL</li></ul>"
        "<script>alert('xss')</script>"
        "<attachment id='att-1'></attachment>"
    )
    extracted = extract_message_body({"contentType": "html", "content": html})
    assert "## Sprint Plan" in extracted
    assert "Ship Teams connector." in extracted
    assert "- Delta sync" in extracted
    assert "- Private ACL" in extracted
    assert "alert" not in extracted


def test_extract_message_body_handles_plain_text() -> None:
    assert (
        extract_message_body({"contentType": "text", "content": "  Hello   world \n\n  done  "})
        == "Hello world\n\ndone"
    )


# --- full sync: teams, channels, threads, replies, files & ACL isolation -----


@pytest.mark.asyncio
async def test_full_sync_groups_threads_files_and_isolates_private_channel_acl(
    stub_egress: None,
) -> None:
    fake = FakeMsTeams()
    fake.add_team(
        "team-1",
        display_name="Platform",
        members=[aad_member("alice@acme.test", roles=["owner"]), aad_member("bob@acme.test")],
    )
    # Standard channel inherits team members (Alice + Bob).
    fake.add_channel("team-1", "19:general@thread.tacv2", display_name="General")
    fake.add_message(
        "team-1",
        "19:general@thread.tacv2",
        "msg-1",
        subject="Q3 Architecture",
        body_html="<p>Proposed search upgrade.</p>",
        author="Alice",
        created="2026-07-18T09:00:00Z",
        modified="2026-07-18T09:00:00Z",
    )
    fake.add_reply(
        "team-1",
        "19:general@thread.tacv2",
        "msg-1",
        "rep-1",
        body="Looks solid to me.",
        author="Bob",
        created="2026-07-18T09:10:00Z",
    )
    fake.add_reply(
        "team-1",
        "19:general@thread.tacv2",
        "msg-1",
        "rep-deleted",
        body="Should be excluded",
        author="Bob",
        created="2026-07-18T09:15:00Z",
        deleted_at="2026-07-18T09:16:00Z",
    )
    # System event & soft-deleted root message should be ignored.
    fake.add_message(
        "team-1",
        "19:general@thread.tacv2",
        "msg-sys",
        body_html="",
        message_type="systemEventMessage",
    )
    fake.add_message(
        "team-1",
        "19:general@thread.tacv2",
        "msg-del",
        body_html="<p>Deleted root</p>",
        deleted_at="2026-07-18T09:30:00Z",
    )
    # Channel files: 1 supported PDF, 1 unsupported binary, 1 oversize PDF.
    fake.add_channel_file(
        "team-1",
        "19:general@thread.tacv2",
        "file-pdf",
        name="roadmap.pdf",
        mime="application/pdf",
        content=b"%PDF-1.4 roadmap",
    )
    fake.add_channel_file(
        "team-1",
        "19:general@thread.tacv2",
        "file-exe",
        name="installer.exe",
        mime="application/octet-stream",
        content=b"MZ...",
    )
    fake.add_channel_file(
        "team-1",
        "19:general@thread.tacv2",
        "file-huge",
        name="huge.pdf",
        mime="application/pdf",
        content=b"x" * 10,
        declared_size=get_settings().msteams_fetch_max_bytes + 1,
    )

    # Private channel: ONLY Carol is a direct member (Alice & Bob are team members
    # and MUST NOT see it — INV-2!).
    fake.add_channel(
        "team-1",
        "19:sec-priv@thread.tacv2",
        display_name="Security-Private",
        membership_type="private",
        members=[aad_member("carol@acme.test", roles=["owner"])],
    )
    fake.add_message(
        "team-1",
        "19:sec-priv@thread.tacv2",
        "msg-priv-1",
        subject="Incident Postmortem",
        body_html="<p>Confidential root cause.</p>",
        author="Carol",
    )

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(team_ids=["team-1"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert isinstance(result, FullSyncResult)
    assert result.baseline_cursor is not None
    assert result.skipped_count == 2  # installer.exe + huge.pdf

    by_ext = {doc.external_id: doc for doc in result.docs}
    assert set(by_ext) == {
        "thread:team-1:19:general@thread.tacv2:msg-1",
        "file:team-1:19:general@thread.tacv2:file-pdf",
        "thread:team-1:19:sec-priv@thread.tacv2:msg-priv-1",
    }

    general_thread = by_ext["thread:team-1:19:general@thread.tacv2:msg-1"]
    assert general_thread.title == "Q3 Architecture"
    assert "Proposed search upgrade." in general_thread.text
    assert "## Replies" in general_thread.text
    assert "Looks solid to me." in general_thread.text
    assert "Should be excluded" not in general_thread.text
    assert general_thread.url.startswith("https://teams.microsoft.com/l/message/")
    assert general_thread.acl is not None
    assert general_thread.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})
    assert "channel:team-1:19:general@thread.tacv2" in general_thread.acl.scope_ids

    pdf_doc = by_ext["file:team-1:19:general@thread.tacv2:file-pdf"]
    assert pdf_doc.data == b"%PDF-1.4 roadmap"
    assert pdf_doc.mime_type == "application/pdf"
    assert pdf_doc.acl is not None
    assert pdf_doc.acl.principals == general_thread.acl.principals

    # INV-2 private channel isolation: ONLY Carol; Alice (team owner) & Bob denied!
    priv_thread = by_ext["thread:team-1:19:sec-priv@thread.tacv2:msg-priv-1"]
    assert priv_thread.acl is not None
    assert priv_thread.acl.principals == frozenset({f"user:{CAROL_ID}"})
    assert f"user:{ALICE_ID}" not in priv_thread.acl.principals
    assert f"user:{BOB_ID}" not in priv_thread.acl.principals


@pytest.mark.asyncio
async def test_full_sync_skips_private_channel_fail_closed_when_acl_fetch_fails(
    stub_egress: None,
) -> None:
    fake = FakeMsTeams()
    fake.add_team("team-1", members=[aad_member("alice@acme.test", roles=["owner"])])
    fake.add_channel(
        "team-1",
        "19:priv@thread.tacv2",
        display_name="Secret",
        membership_type="private",
    )
    fake.add_message("team-1", "19:priv@thread.tacv2", "msg-secret", body_html="<p>Top secret</p>")
    fake.fail_channel_members_for.add(("team-1", "19:priv@thread.tacv2"))

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(team_ids=["team-1"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    # Never ingest a private channel's messages when its membership cannot be verified!
    assert result.docs == ()
    assert result.skipped_count == 1


@pytest.mark.asyncio
async def test_full_sync_retries_429_and_respects_channel_allowlist(stub_egress: None) -> None:
    fake = FakeMsTeams()
    fake.add_team("team-1", members=[aad_member("alice@acme.test")])
    fake.add_channel("team-1", "19:keep@thread.tacv2", display_name="Keep")
    fake.add_channel("team-1", "19:drop@thread.tacv2", display_name="Drop")
    fake.add_message("team-1", "19:keep@thread.tacv2", "msg-keep", body_html="<p>Kept</p>")
    fake.add_message("team-1", "19:drop@thread.tacv2", "msg-drop", body_html="<p>Dropped</p>")
    fake.rate_limit_once_paths.add("/messages/delta")

    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(
            _source(team_ids=["team-1"], channel_ids=["19:keep@thread.tacv2"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert [d.external_id for d in result.docs] == ["thread:team-1:19:keep@thread.tacv2:msg-keep"]


# --- incremental delta sync, deletions, replies & cascades -------------------


@pytest.mark.asyncio
async def test_incremental_delta_sync_handles_upserts_deletions_and_reply_updates(
    stub_egress: None,
) -> None:
    fake = FakeMsTeams()
    ch_id = "19:general@thread.tacv2"
    fake.add_team("team-1", members=[aad_member("alice@acme.test")])
    fake.add_channel("team-1", ch_id, display_name="General")
    parent_msg = fake.add_message(
        "team-1",
        ch_id,
        "msg-parent",
        subject="Deploy Notes",
        body_html="<p>Initial deploy</p>",
    )
    fake.add_reply("team-1", ch_id, "msg-parent", "rep-new", body="Rollback not needed.")

    # Bootstrap full sync to obtain baseline cursor.
    async with _guarded_client(fake) as http:
        full = await CONNECTOR.sync(
            _source(team_ids=["team-1"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )
    assert full.baseline_cursor is not None

    # Script incremental delta page: 1 new thread, 1 reply edit on msg-parent,
    # 1 @removed thread, 1 soft-deleted (deletedDateTime) thread.
    baseline_token = f"baseline-team-1-{ch_id}"
    new_msg = fake.add_message(
        "team-1",
        ch_id,
        "msg-new",
        subject="New Thread",
        body_html="<p>Fresh announcement</p>",
        modified="2026-07-18T11:00:00Z",
    )
    fake.delta_pages[baseline_token] = {
        "value": [
            new_msg,
            {
                "id": "rep-new",
                "replyToId": parent_msg["id"],
                "createdDateTime": "2026-07-18T11:01:00Z",
                "body": {"contentType": "text", "content": "Rollback not needed."},
            },
            {"id": "msg-gone-1", "@removed": {"reason": "deleted"}},
            {
                "id": "msg-gone-2",
                "deletedDateTime": "2026-07-18T11:02:00Z",
                "body": {"contentType": "html", "content": ""},
            },
        ],
        "@odata.deltaLink": fake.delta_url("team-1", ch_id, "delta-after-1"),
    }

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(team_ids=["team-1"]),
                full.baseline_cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert {doc.external_id for doc in page.upserts} == {
        f"thread:team-1:{ch_id}:msg-new",
        f"thread:team-1:{ch_id}:msg-parent",
    }
    assert page.deleted_external_ids == frozenset(
        {
            f"thread:team-1:{ch_id}:msg-gone-1",
            f"thread:team-1:{ch_id}:msg-gone-2",
        }
    )
    assert "delta-after-1" in page.next_cursor


@pytest.mark.asyncio
async def test_incremental_sync_cascade_on_private_channel_membership_revocation(
    stub_egress: None,
) -> None:
    fake = FakeMsTeams()
    ch_id = "19:priv@thread.tacv2"
    fake.add_team("team-1", members=[aad_member("alice@acme.test"), aad_member("bob@acme.test")])
    fake.add_channel(
        "team-1",
        ch_id,
        display_name="Exec",
        membership_type="private",
        members=[aad_member("alice@acme.test"), aad_member("bob@acme.test")],
    )
    fake.add_message("team-1", ch_id, "msg-1", body_html="<p>Board memo</p>")

    async with _guarded_client(fake) as http:
        full = await CONNECTOR.sync(
            _source(team_ids=["team-1"]),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )
    assert full.baseline_cursor is not None
    assert full.docs[0].acl is not None
    assert full.docs[0].acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})

    # Revoke Bob from the private channel; delta feed returns NO message changes.
    fake.channel_members[("team-1", ch_id)] = [aad_member("alice@acme.test")]

    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(team_ids=["team-1"]),
                full.baseline_cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert f"channel:team-1:{ch_id}" in page.stale_scope_ids
    assert len(page.upserts) == 1
    assert page.upserts[0].acl is not None
    assert page.upserts[0].acl.principals == frozenset({f"user:{ALICE_ID}"})
    assert f"user:{BOB_ID}" not in page.upserts[0].acl.principals


@pytest.mark.asyncio
async def test_incremental_sync_cascade_enumeration_failure_and_budget_exhaustion(
    stub_egress: None,
) -> None:
    ch_id = "19:general@thread.tacv2"

    # 1. Enumeration failure -> PageIntegrity.INCOMPLETE
    fake = FakeMsTeams()
    fake.add_team("team-1", members=[aad_member("alice@acme.test")])
    fake.add_channel("team-1", ch_id, display_name="General")
    fake.add_message("team-1", ch_id, "msg-1", body_html="<p>hello</p>")
    fake.fail_messages_for.add(("team-1", ch_id))
    stale_cursor = json.dumps(
        {
            "v": 1,
            "teams": ["team-1"],
            "channels": {
                f"team-1:{ch_id}": {
                    "delta_link": fake.delta_url("team-1", ch_id, "tok-1"),
                    "last_modified": "2026-07-18T10:00:00Z",
                    "membership_hash": "old-hash-forcing-cascade",
                }
            },
        }
    )
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(team_ids=["team-1"]),
                stale_cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )
    assert any(p.integrity is PageIntegrity.INCOMPLETE for p in pages)
    assert any(f"channel:team-1:{ch_id}" in p.stale_scope_ids for p in pages)

    # 2. Budget exhaustion -> PageIntegrity.INCOMPLETE
    fake2 = FakeMsTeams()
    fake2.add_team("team-1", members=[aad_member("alice@acme.test")])
    fake2.add_channel("team-1", ch_id, display_name="General")
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fake2.add_message("team-1", ch_id, f"msg-{idx}", body_html=f"<p>body {idx}</p>")
    async with _guarded_client(fake2) as http:
        pages2 = await _drain(
            CONNECTOR.fetch_changes(
                _source(team_ids=["team-1"]),
                stale_cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )
    assert any(p.integrity is PageIntegrity.INCOMPLETE for p in pages2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_cursor",
    [
        "not-json",
        '{"v":99,"teams":["team-1"],"channels":{}}',
        '{"v":1,"teams":["team-other"],"channels":{}}',
        '{"v":1,"teams":["team-1"],"channels":"bad"}',
        (
            '{"v":1,"teams":["team-1"],"channels":{"team-1:ch":'
            '{"delta_link":"https://evil.test/v1.0/delta","last_modified":null,"membership_hash":"x"}}}'
        ),
    ],
)
async def test_fetch_changes_rejects_malformed_or_mismatched_cursors(
    stub_egress: None, bad_cursor: str
) -> None:
    fake = FakeMsTeams()
    fake.add_team("team-1", members=[aad_member("alice@acme.test")])
    async with _guarded_client(fake) as http:
        with pytest.raises(CursorExpiredError):
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(team_ids=["team-1"]),
                    bad_cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body"),
    [
        (410, {"error": {"code": "syncStateNotFound"}}),
        (400, {"error": {"code": "syncStateNotFound"}}),
        (400, {"error": {"code": "BadRequest", "innerError": {"code": "resyncRequired"}}}),
    ],
)
async def test_fetch_changes_maps_graph_expired_delta_errors_to_cursor_expired(
    stub_egress: None, status: int, body: dict[str, Any]
) -> None:
    fake = FakeMsTeams()
    ch_id = "19:general@thread.tacv2"
    members = [aad_member("alice@acme.test")]
    fake.add_team("team-1", members=members)
    fake.add_channel("team-1", ch_id, display_name="General")
    fake.delta_status_by_token["dead-token"] = (status, body)
    cursor = json.dumps(
        {
            "v": 1,
            "teams": ["team-1"],
            "channels": {
                f"team-1:{ch_id}": {
                    "delta_link": fake.delta_url("team-1", ch_id, "dead-token"),
                    "last_modified": "2026-07-18T10:00:00Z",
                    "membership_hash": _compute_membership_hash(
                        membership_type="standard", team_members=members, channel_members=[]
                    ),
                }
            },
        }
    )
    async with _guarded_client(fake) as http:
        with pytest.raises(CursorExpiredError):
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(team_ids=["team-1"]),
                    cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


# --- ACL mapping negative tests (INV-1, INV-2) -------------------------------


def test_map_acl_private_and_shared_channels_never_leak_team_or_public() -> None:
    team_members = [
        {"type": "anyone", "roles": []},
        aad_member("alice@acme.test", roles=["owner"]),
        aad_member("bob@acme.test", roles=[]),
    ]
    for mtype in ("private", "shared"):
        raw: Mapping[str, object] = {
            "membership_type": mtype,
            "team_members": team_members,
            "channel_members": [aad_member("carol@acme.test", roles=["owner"])],
        }
        mapped = CONNECTOR.map_acl(raw, DEFAULT_CTX)
        assert mapped == frozenset({f"user:{CAROL_ID}"})
        assert f"user:{ALICE_ID}" not in mapped
        assert f"user:{BOB_ID}" not in mapped
        assert "tenant" not in mapped


def test_map_acl_denies_foreign_tenant_and_unattested_users() -> None:
    raw: Mapping[str, object] = {
        "membership_type": "standard",
        "team_members": [
            aad_member("foreign@other-tenant.test", roles=["owner"]),
            aad_member("unattested@acme.test", roles=[]),
        ],
        "channel_members": [],
    }
    mapped = CONNECTOR.map_acl(raw, DEFAULT_CTX)
    assert mapped == frozenset()
    assert f"user:{FOREIGN_TENANT_USER_ID}" not in mapped


def test_map_acl_fails_closed_on_incomplete_or_unknown_membership_type() -> None:
    members = [aad_member("alice@acme.test", roles=["owner"])]
    assert (
        CONNECTOR.map_acl(
            {
                "membership_type": "standard",
                "team_members": members,
                "channel_members": [],
                "incomplete": True,
            },
            DEFAULT_CTX,
        )
        == frozenset()
    )
    assert (
        CONNECTOR.map_acl(
            {
                "membership_type": "unknownChannelKind",
                "team_members": members,
                "channel_members": members,
            },
            DEFAULT_CTX,
        )
        == frozenset()
    )
    assert (
        CONNECTOR.map_acl(
            {
                "membership_type": "private",
                "team_members": [],
                "channel_members": [{"type": "anyone", "roles": []}],
            },
            DEFAULT_CTX,
        )
        == frozenset()
    )


# --- SDK execution-context prohibitions (P1/P2/P3) ---------------------------


def test_msteams_package_satisfies_execution_context_prohibitions() -> None:
    check_execution_context_prohibitions(connector_package_path("msteams"))
