"""Offline tests for the Salesforce connector (Issue #1152, ADR-0019).

Covers:
* config validation & strict Salesforce host pinning;
* OAuth 2.0 spec, configured instance host pinning, egress guard, identity & health;
* full SOQL ``sync()`` across Accounts, Opportunities, Cases, Contacts, Notes,
  and Knowledge articles (Lightning deep links, rich-text extraction, pagination,
  oversize cap, 429 retry, fail-closed ACL skip);
* incremental ``fetch_changes()`` (``SystemModstamp`` cursor round-trip,
  ``getDeleted`` reconciliation, Knowledge archival/NOT_REPLICABLE, Account
  parent-child implicit-sharing cascade, enumeration failure & budget exhaustion
  ``PageIntegrity.INCOMPLETE``, expired-cursor fallback);
* pure sharing-rule / ``UserRecordAccess`` ACL negative tests (INV-1, INV-2).
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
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
    SyncPage,
)
from app.connectors.oauth import EgressNotAllowedError, build_authenticated_client
from app.connectors.salesforce import CONNECTOR, SalesforceConnector
from app.connectors.salesforce.acl import map_acl
from app.connectors.salesforce.connector import (
    _CASCADE_REFETCH_BUDGET,
    SUPPORTED_OBJECTS,
    extract_rich_text,
)
from app.core import config as core_config
from app.domain.entities import Source, SourceStatus

ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
TENANT_B_USER_ID = uuid.UUID("99999999-9999-4999-8999-999999999999")

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": ALICE_ID,
        "bob@acme.test": BOB_ID,
    },
    evaluated_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
)

_ID_IN_RE = re.compile(r"IN\s*\(([^)]+)\)")
_EQ_ID_RE = re.compile(r"=\s*'([A-Za-z0-9]{15,18})'")
_MODSTAMP_RE = re.compile(r"SystemModstamp\s*>=\s*(\S+)")


def _source(
    *,
    instance_url: str = "https://login.salesforce.com",
    objects: list[str] | None = None,
    api_version: str = "v60.0",
    lightning_url: str | None = None,
) -> Source:
    now = datetime.now(UTC)
    cfg: dict[str, object] = {
        "instance_url": instance_url,
        "api_version": api_version,
    }
    if objects is not None:
        cfg["objects"] = objects
    if lightning_url is not None:
        cfg["lightning_url"] = lightning_url
    validated = CONNECTOR.validate_config(cfg)
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=ALICE_ID,
        type="salesforce",
        config=validated,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


async def _drain(stream: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in stream]


class FakeSalesforce:
    """In-memory scriptable Salesforce REST/SOQL/Replication double (offline)."""

    def __init__(self) -> None:
        self.userinfo_email: str | None = "admin@acme.test"
        self.fail_userinfo = False
        self.fail_all = False
        self.rate_limit_remaining = 0

        self.users: dict[str, dict[str, Any]] = {}
        self.accounts: dict[str, dict[str, Any]] = {}
        self.opportunities: dict[str, dict[str, Any]] = {}
        self.cases: dict[str, dict[str, Any]] = {}
        self.contacts: dict[str, dict[str, Any]] = {}
        self.notes: dict[str, dict[str, Any]] = {}
        self.knowledge: dict[str, dict[str, Any]] = {}

        # sobject -> record_id -> list[share_row]
        self.shares: dict[str, dict[str, list[dict[str, Any]]]] = {
            "Account": {},
            "Opportunity": {},
            "Case": {},
            "Contact": {},
        }
        # record_id -> list[UserRecordAccess row]
        self.ura: dict[str, list[dict[str, Any]]] = {}

        # Incremental overrides
        self.changed_accounts: dict[str, list[dict[str, Any]]] = {}
        self.changed_by_object: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.deleted_by_object: dict[str, list[str]] = {}
        self.expired_deleted_starts: set[str] = set()
        self.http_410_starts: set[str] = set()
        self.not_replicable_objects: set[str] = set()
        self.fault_starts: set[str] = set()

        # Failure injection
        self.fail_shares_for: set[str] = set()
        self.fail_ura_for: set[str] = set()
        self.fail_children_for: set[str] = set()
        self.paginated_pages: dict[str, dict[str, Any]] = {}
        self.next_url_override: str | None = None
        self.requests: list[str] = []

    def add_user(self, user_id: str, email: str, *, active: bool = True) -> dict[str, Any]:
        row = {"Id": user_id, "Email": email, "IsActive": active}
        self.users[user_id] = row
        return row

    def _owner_blob(self, owner_id: str) -> dict[str, Any] | None:
        user = self.users.get(owner_id)
        if user is None:
            return None
        return {"Email": user["Email"], "IsActive": user["IsActive"]}

    def add_account(
        self,
        acc_id: str,
        *,
        name: str,
        owner_id: str,
        industry: str = "Technology",
        description: str = "Enterprise customer",
        modstamp: str = "2026-07-18T10:05:00.000+0000",
        shares: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "Id": acc_id,
            "Name": name,
            "Type": "Customer",
            "Industry": industry,
            "Website": "https://acme.example",
            "Phone": "555-0100",
            "BillingCity": "San Francisco",
            "BillingState": "CA",
            "BillingCountry": "USA",
            "Description": description,
            "OwnerId": owner_id,
            "Owner": self._owner_blob(owner_id),
            "SystemModstamp": modstamp,
        }
        self.accounts[acc_id] = rec
        self.shares["Account"][acc_id] = shares if shares is not None else []
        return rec

    def add_opportunity(
        self,
        opp_id: str,
        *,
        name: str,
        account_id: str,
        owner_id: str,
        stage: str = "Negotiation",
        amount: float = 150000.0,
        modstamp: str = "2026-07-18T10:06:00.000+0000",
        shares: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        acc_name = self.accounts.get(account_id, {}).get("Name", "Acme Corp")
        rec: dict[str, Any] = {
            "Id": opp_id,
            "Name": name,
            "StageName": stage,
            "Amount": amount,
            "CloseDate": "2026-09-30",
            "Probability": 75,
            "Type": "Renewal",
            "NextStep": "Legal redlines",
            "Description": "Annual enterprise license renewal",
            "AccountId": account_id,
            "Account": {"Name": acc_name},
            "OwnerId": owner_id,
            "Owner": self._owner_blob(owner_id),
            "SystemModstamp": modstamp,
        }
        self.opportunities[opp_id] = rec
        self.shares["Opportunity"][opp_id] = shares if shares is not None else []
        return rec

    def add_case(
        self,
        case_id: str,
        *,
        case_number: str,
        subject: str,
        account_id: str,
        owner_id: str,
        status: str = "Open",
        priority: str = "High",
        modstamp: str = "2026-07-18T10:07:00.000+0000",
        shares: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        acc_name = self.accounts.get(account_id, {}).get("Name", "Acme Corp")
        rec: dict[str, Any] = {
            "Id": case_id,
            "CaseNumber": case_number,
            "Subject": subject,
            "Status": status,
            "Priority": priority,
            "Origin": "Email",
            "Type": "Problem",
            "Reason": "SSO",
            "Description": "Customer cannot complete SAML login.",
            "AccountId": account_id,
            "Account": {"Name": acc_name},
            "OwnerId": owner_id,
            "Owner": self._owner_blob(owner_id),
            "SystemModstamp": modstamp,
        }
        self.cases[case_id] = rec
        self.shares["Case"][case_id] = shares if shares is not None else []
        return rec

    def add_contact(
        self,
        contact_id: str,
        *,
        name: str,
        account_id: str,
        owner_id: str,
        email: str = "vp@customer.example",
        modstamp: str = "2026-07-18T10:08:00.000+0000",
        shares: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        acc_name = self.accounts.get(account_id, {}).get("Name", "Acme Corp")
        rec: dict[str, Any] = {
            "Id": contact_id,
            "Name": name,
            "Title": "VP Engineering",
            "Department": "Platform",
            "Email": email,
            "Phone": "555-0199",
            "Description": "Primary technical decision maker.",
            "AccountId": account_id,
            "Account": {"Name": acc_name},
            "OwnerId": owner_id,
            "Owner": self._owner_blob(owner_id),
            "SystemModstamp": modstamp,
        }
        self.contacts[contact_id] = rec
        self.shares["Contact"][contact_id] = shares if shares is not None else []
        return rec

    def add_note(
        self,
        note_id: str,
        *,
        title: str,
        body: str,
        parent_id: str,
        owner_id: str,
        is_private: bool = False,
        modstamp: str = "2026-07-18T10:09:00.000+0000",
        ura: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "Id": note_id,
            "Title": title,
            "Body": body,
            "ParentId": parent_id,
            "IsPrivate": is_private,
            "OwnerId": owner_id,
            "Owner": self._owner_blob(owner_id),
            "SystemModstamp": modstamp,
        }
        self.notes[note_id] = rec
        self.ura[note_id] = ura if ura is not None else []
        return rec

    def add_knowledge(
        self,
        article_id: str,
        *,
        title: str,
        summary: str,
        owner_id: str,
        article_number: str = "000001001",
        publish_status: str = "Online",
        is_visible_in_pkb: bool = False,
        modstamp: str = "2026-07-18T10:10:00.000+0000",
        ura: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "Id": article_id,
            "Title": title,
            "Summary": summary,
            "UrlName": title.lower().replace(" ", "-"),
            "ArticleNumber": article_number,
            "PublishStatus": publish_status,
            "Language": "en_US",
            "IsVisibleInApp": True,
            "IsVisibleInPkb": is_visible_in_pkb,
            "IsVisibleInCsp": False,
            "IsVisibleInPrm": False,
            "OwnerId": owner_id,
            "Owner": self._owner_blob(owner_id),
            "SystemModstamp": modstamp,
        }
        self.knowledge[article_id] = rec
        self.ura[article_id] = ura if ura is not None else []
        return rec

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        if self.fail_all:
            return httpx.Response(500, json=[{"errorCode": "SERVER_ERROR", "message": "boom"}])
        if self.rate_limit_remaining > 0:
            self.rate_limit_remaining -= 1
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "rate limit"})

        path = request.url.path
        params = request.url.params

        if path.endswith("/services/oauth2/userinfo"):
            if self.fail_userinfo:
                return httpx.Response(401, json={"error": "invalid_token"})
            return self._json({"email": self.userinfo_email} if self.userinfo_email else {})

        if path in self.paginated_pages:
            return self._json(self.paginated_pages[path])

        if path.endswith("/deleted/"):
            start = params.get("start", "")
            sobject = path.split("/sobjects/")[1].split("/")[0]
            if start in self.http_410_starts:
                return httpx.Response(410, json=[{"errorCode": "GONE"}])
            if start in self.expired_deleted_starts:
                return httpx.Response(
                    400,
                    json=[
                        {
                            "errorCode": "INVALID_REPLICATION_DATE",
                            "message": "startDate older than 30 days",
                        }
                    ],
                )
            if start in self.fault_starts:
                return httpx.Response(500, json=[{"errorCode": "SERVER_ERROR"}])
            if sobject in self.not_replicable_objects:
                return httpx.Response(
                    400,
                    json=[{"errorCode": "NOT_REPLICABLE", "message": "not replicable"}],
                )
            ids = self.deleted_by_object.get(sobject, [])
            return self._json(
                {
                    "deletedRecords": [
                        {"id": rid, "deletedDate": "2026-07-18T10:15:00.000+0000"} for rid in ids
                    ]
                }
            )

        if path.endswith("/query"):
            return self._handle_soql(params.get("q", ""))

        return httpx.Response(404, json={"error": "unrouted"})

    def _handle_soql(self, soql: str) -> httpx.Response:
        if "FROM User " in soql:
            active = [u for u in self.users.values() if u.get("IsActive") is True]
            return self._json({"done": True, "records": active})

        if "FROM UserRecordAccess " in soql:
            ids = self._extract_in_ids(soql)
            if any(rid in self.fail_ura_for for rid in ids):
                return httpx.Response(500, json=[{"errorCode": "SERVER_ERROR"}])
            rows: list[dict[str, Any]] = []
            for rid in ids:
                rows.extend(self.ura.get(rid, []))
            return self._json({"done": True, "records": rows})

        for base_obj, share_name in (
            ("Account", "AccountShare"),
            ("Opportunity", "OpportunityShare"),
            ("Case", "CaseShare"),
            ("Contact", "ContactShare"),
        ):
            if f"FROM {share_name} " in soql:
                ids = self._extract_in_ids(soql)
                if base_obj in self.fail_shares_for or any(
                    rid in self.fail_shares_for for rid in ids
                ):
                    return httpx.Response(500, json=[{"errorCode": "SERVER_ERROR"}])
                rows = []
                for rid in ids:
                    rows.extend(self.shares[base_obj].get(rid, []))
                return self._json({"done": True, "records": rows})

        # Child-of-account cascade queries
        for child_obj, store, fk in (
            ("Opportunity", self.opportunities, "AccountId"),
            ("Case", self.cases, "AccountId"),
            ("Contact", self.contacts, "AccountId"),
            ("Note", self.notes, "ParentId"),
        ):
            if f"FROM {child_obj} WHERE {fk} =" in soql:
                match = _EQ_ID_RE.search(soql)
                acc_id = match.group(1) if match else ""
                if acc_id in self.fail_children_for:
                    return httpx.Response(500, json=[{"errorCode": "SERVER_ERROR"}])
                matched = [dict(r) for r in store.values() if r.get(fk) == acc_id]
                return self._json({"done": True, "records": matched})

        # Incremental or full object queries
        stores: tuple[tuple[str, dict[str, dict[str, Any]]], ...] = (
            ("Account", self.accounts),
            ("Opportunity", self.opportunities),
            ("Case", self.cases),
            ("Contact", self.contacts),
            ("Note", self.notes),
            ("Knowledge__kav", self.knowledge),
        )
        for sobject, store in stores:
            if f"FROM {sobject}" not in soql:
                continue
            mod_match = _MODSTAMP_RE.search(soql)
            if mod_match:
                since = mod_match.group(1)
                if since in self.fault_starts:
                    return httpx.Response(500, json=[{"errorCode": "SERVER_ERROR"}])
                if sobject == "Account" and since in self.changed_accounts:
                    return self._json({"done": True, "records": list(self.changed_accounts[since])})
                if (sobject, since) in self.changed_by_object:
                    return self._json(
                        {"done": True, "records": list(self.changed_by_object[(sobject, since)])}
                    )
                return self._json({"done": True, "records": []})

            # Full query
            records = [dict(r) for r in store.values()]
            if sobject == "Knowledge__kav":
                records = [r for r in records if r.get("PublishStatus") == "Online"]
            if self.next_url_override is not None and sobject == "Account":
                return self._json(
                    {
                        "done": False,
                        "records": records[:1],
                        "nextRecordsUrl": self.next_url_override,
                    }
                )
            return self._json({"done": True, "records": records})

        return self._json({"done": True, "records": []})

    @staticmethod
    def _extract_in_ids(soql: str) -> list[str]:
        match = _ID_IN_RE.search(soql)
        if not match:
            return []
        return [part.strip().strip("'") for part in match.group(1).split(",") if part.strip()]

    @staticmethod
    def _json(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps(payload), headers={"content-type": "application/json"}
        )


@asynccontextmanager
async def _guarded_client(fake: FakeSalesforce) -> AsyncIterator[httpx.AsyncClient]:
    spec = CONNECTOR.oauth_spec()
    client = build_authenticated_client(
        spec,
        access_token="sf-test-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
def stub_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "13.108.246.34")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)


def _patch_sf_settings(
    monkeypatch: pytest.MonkeyPatch,
    *,
    client_id: str = "sf-client-id",
    client_secret: str = "sf-client-secret",
    instance_host: str = "",
    max_bytes: int = 20 * 1024 * 1024,
) -> None:
    monkeypatch.setattr(
        core_config,
        "get_settings",
        lambda: SimpleNamespace(
            salesforce_oauth_client_id=client_id,
            salesforce_oauth_client_secret=client_secret,
            salesforce_instance_host=instance_host,
            salesforce_fetch_max_bytes=max_bytes,
        ),
    )


# --- config validation -------------------------------------------------------


def test_validate_config_normalizes_defaults_and_urls() -> None:
    normalized = SalesforceConnector.validate_config(
        {
            "instance_url": "HTTPS://Acme.My.Salesforce.COM/",
            "lightning_url": "https://ACME.lightning.force.com/",
        }
    )
    assert normalized == {
        "instance_url": "https://acme.my.salesforce.com",
        "objects": list(SUPPORTED_OBJECTS),
        "api_version": "v60.0",
        "lightning_url": "https://acme.lightning.force.com",
    }


def test_validate_config_deduplicates_objects() -> None:
    normalized = SalesforceConnector.validate_config(
        {
            "instance_url": "https://acme.my.salesforce.com",
            "objects": ["Account", "Case", "Account"],
            "api_version": "v62.0",
        }
    )
    assert normalized["objects"] == ["Account", "Case"]
    assert normalized["api_version"] == "v62.0"


@pytest.mark.parametrize(
    "bad_config",
    [
        {},
        {"instance_url": "http://acme.my.salesforce.com"},
        {"instance_url": "https://evil.example.com"},
        {"instance_url": "https://acme.salesforce.com.evil.com"},
        {"instance_url": "https://salesforce.com"},
        {"instance_url": "https://user:pass@acme.my.salesforce.com"},
        {"instance_url": "https://acme.my.salesforce.com:8443"},
        {"instance_url": "https://acme.my.salesforce.com/services/data"},
        {"instance_url": "https://acme.my.salesforce.com", "objects": []},
        {"instance_url": "https://acme.my.salesforce.com", "objects": ["Lead"]},
        {"instance_url": "https://acme.my.salesforce.com", "objects": [123]},
        {"instance_url": "https://acme.my.salesforce.com", "api_version": "v60"},
        {"instance_url": "https://acme.my.salesforce.com", "lightning_url": "https://evil.com"},
        {"instance_url": "https://acme.my.salesforce.com", "unknown_key": True},
    ],
)
def test_validate_config_rejects_invalid_inputs(bad_config: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError):
        SalesforceConnector.validate_config(bad_config)


# --- OAuth spec, pinned hosts & health ---------------------------------------


def test_oauth_spec_pins_login_and_configured_instance_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_sf_settings(monkeypatch, instance_host="acme.my.salesforce.com")
    spec = SalesforceConnector.oauth_spec()
    assert spec.authorize_url == "https://login.salesforce.com/services/oauth2/authorize"
    assert spec.token_url == "https://login.salesforce.com/services/oauth2/token"
    assert spec.allowed_hosts == ("login.salesforce.com", "acme.my.salesforce.com")
    assert "api" in spec.scopes and "refresh_token" in spec.scopes


@pytest.mark.parametrize(
    "bad_host",
    [
        "",
        "evil.example.com",
        "*.salesforce.com",
        "acme.salesforce.com.evil.com",
        "https://acme.my.salesforce.com",
        "acme.my.salesforce.com:443",
        "user@acme.my.salesforce.com",
    ],
)
def test_oauth_spec_ignores_invalid_configured_instance_host(
    monkeypatch: pytest.MonkeyPatch, bad_host: str
) -> None:
    _patch_sf_settings(monkeypatch, instance_host=bad_host)
    spec = SalesforceConnector.oauth_spec()
    assert spec.allowed_hosts == ("login.salesforce.com",)


async def test_egress_guard_blocks_unpinned_host(
    stub_egress: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_sf_settings(monkeypatch, instance_host="")
    fake = FakeSalesforce()
    async with _guarded_client(fake) as http:
        with pytest.raises(EgressNotAllowedError):
            await http.get("https://evil.salesforce.com/services/data/v60.0/query")


async def test_health_and_fetch_account_email(stub_egress: None) -> None:
    fake = FakeSalesforce()
    src = _source()
    async with _guarded_client(fake) as http:
        email = await CONNECTOR.fetch_account_email(http)
        assert email == "admin@acme.test"
        ok = await CONNECTOR.health(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert ok.healthy is True
        assert ok.detail == "admin@acme.test"

    fake.fail_userinfo = True
    async with _guarded_client(fake) as http:
        bad = await CONNECTOR.health(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert bad.healthy is False


# --- full sync across all 6 sObjects -----------------------------------------


async def test_full_sync_indexes_all_six_objects_with_deep_links_and_acls(
    stub_egress: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_sf_settings(monkeypatch, instance_host="acme.my.salesforce.com")
    fake = FakeSalesforce()
    fake.add_user("005000000000001AAA", "alice@acme.test")
    fake.add_user("005000000000002AAA", "bob@acme.test")
    fake.add_user("005000000000003AAA", "unattested@acme.test")
    fake.add_user("005000000000004AAA", "inactive@acme.test", active=False)

    fake.add_account(
        "001000000000001AAA",
        name="Acme Corp",
        owner_id="005000000000001AAA",
        shares=[
            {
                "AccountId": "001000000000001AAA",
                "UserOrGroupId": "005000000000002AAA",
                "AccountAccessLevel": "Read",
                "RowCause": "Manual",
            },
            {
                "AccountId": "001000000000001AAA",
                "UserOrGroupId": "00G000000000001AAA",
                "AccountAccessLevel": "Read",
                "RowCause": "Rule",
            },
        ],
    )
    fake.add_opportunity(
        "006000000000001AAA",
        name="Enterprise Expansion",
        account_id="001000000000001AAA",
        owner_id="005000000000001AAA",
    )
    fake.add_case(
        "500000000000001AAA",
        case_number="0001042",
        subject="SSO Login Failure",
        account_id="001000000000001AAA",
        owner_id="005000000000002AAA",
    )
    fake.add_contact(
        "003000000000001AAA",
        name="Jane Doe",
        account_id="001000000000001AAA",
        owner_id="005000000000001AAA",
    )
    fake.add_note(
        "002000000000001AAA",
        title="Q3 Account Strategy",
        body="<p>Focus on <b>security</b> compliance.</p><script>alert(1)</script>",
        parent_id="001000000000001AAA",
        owner_id="005000000000001AAA",
        is_private=True,
        ura=[
            {
                "RecordId": "002000000000001AAA",
                "UserId": "005000000000002AAA",
                "HasReadAccess": True,
                "direct": False,
            }
        ],
    )
    fake.add_knowledge(
        "ka0000000000001AAA",
        title="Resetting MFA",
        summary="<p>Steps to reset MFA token.</p>",
        owner_id="005000000000001AAA",
        is_visible_in_pkb=True,
    )
    fake.add_knowledge(
        "ka0000000000002AAA",
        title="Internal Escalation Runbook",
        summary="<p>Internal only runbook.</p>",
        owner_id="005000000000001AAA",
        is_visible_in_pkb=False,
        ura=[
            {
                "RecordId": "ka0000000000002AAA",
                "UserId": "005000000000002AAA",
                "HasReadAccess": True,
            }
        ],
    )
    # Draft article must NOT be indexed in full sync
    fake.add_knowledge(
        "ka0000000000003AAA",
        title="Draft Article",
        summary="<p>Not published</p>",
        owner_id="005000000000001AAA",
        publish_status="Draft",
    )

    src = _source(
        instance_url="https://acme.my.salesforce.com",
        lightning_url="https://acme.lightning.force.com",
    )
    async with _guarded_client(fake) as http:
        result = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert result.skipped_count == 0
    assert result.baseline_cursor is not None
    cursor_data = json.loads(result.baseline_cursor)
    assert cursor_data["v"] == 1
    assert set(cursor_data["objects"]) == set(SUPPORTED_OBJECTS)

    by_ext = {doc.external_id: doc for doc in result.docs}
    assert set(by_ext) == {
        "Account:001000000000001AAA",
        "Opportunity:006000000000001AAA",
        "Case:500000000000001AAA",
        "Contact:003000000000001AAA",
        "Note:002000000000001AAA",
        "Knowledge__kav:ka0000000000001AAA",
        "Knowledge__kav:ka0000000000002AAA",
    }

    # Lightning deep links
    assert (
        by_ext["Account:001000000000001AAA"].url
        == "https://acme.lightning.force.com/lightning/r/Account/001000000000001AAA/view"
    )
    assert (
        by_ext["Opportunity:006000000000001AAA"].url
        == "https://acme.lightning.force.com/lightning/r/Opportunity/006000000000001AAA/view"
    )

    # Account ACL: Alice (owner) + Bob (manual share); group rule denied
    acc_acl = by_ext["Account:001000000000001AAA"].acl
    assert acc_acl is not None
    assert acc_acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})
    assert "object:Account" in acc_acl.scope_ids

    # Child Opportunity carries Account scope for implicit-sharing cascade
    opp_acl = by_ext["Opportunity:006000000000001AAA"].acl
    assert opp_acl is not None
    assert opp_acl.scope_ids == frozenset({"object:Opportunity", "account:001000000000001AAA"})

    # Private Note strips script tags and admits direct Owner Alice only
    # (Bob's inherited URA is ignored).
    note_doc = by_ext["Note:002000000000001AAA"]
    assert "alert(1)" not in note_doc.text
    assert "Focus on security compliance." in note_doc.text
    assert note_doc.acl is not None
    assert note_doc.acl.principals == frozenset({f"user:{ALICE_ID}"})
    assert "account:001000000000001AAA" in note_doc.acl.scope_ids

    # Public KB maps to tenant (plus Alice owner); internal KB does NOT include tenant
    pub_kb = by_ext["Knowledge__kav:ka0000000000001AAA"]
    assert pub_kb.acl is not None
    assert "tenant" in pub_kb.acl.principals
    priv_kb = by_ext["Knowledge__kav:ka0000000000002AAA"]
    assert priv_kb.acl is not None
    assert priv_kb.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})
    assert "tenant" not in priv_kb.acl.principals


async def test_full_sync_paginates_next_records_url_and_rejects_unsafe_continuation(
    stub_egress: None,
) -> None:
    fake = FakeSalesforce()
    fake.add_user("005000000000001AAA", "alice@acme.test")
    fake.add_account("001000000000001AAA", name="Account One", owner_id="005000000000001AAA")
    acc2 = fake.add_account("001000000000002AAA", name="Account Two", owner_id="005000000000001AAA")
    fake.next_url_override = "/services/data/v60.0/query/01g000000000001-2000"
    fake.paginated_pages["/services/data/v60.0/query/01g000000000001-2000"] = {
        "done": True,
        "records": [acc2],
    }

    src = _source(objects=["Account"])
    async with _guarded_client(fake) as http:
        res = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert {d.external_id for d in res.docs} == {
        "Account:001000000000001AAA",
        "Account:001000000000002AAA",
    }

    # SSRF / unsafe external nextRecordsUrl must be refused
    fake.next_url_override = "https://evil.example.com/steal"
    async with _guarded_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert exc_info.value.code == "salesforce_api_error"


async def test_full_sync_skips_oversize_record_and_failed_acl_batch_fail_closed(
    stub_egress: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_sf_settings(monkeypatch, max_bytes=200)
    fake = FakeSalesforce()
    fake.add_user("005000000000001AAA", "alice@acme.test")
    fake.add_account(
        "001000000000001AAA",
        name="Huge",
        owner_id="005000000000001AAA",
        description="X" * 500,
    )
    fake.add_opportunity(
        "006000000000001AAA",
        name="Blocked ACL Deal",
        account_id="001000000000001AAA",
        owner_id="005000000000001AAA",
    )
    fake.fail_shares_for.add("Opportunity")

    src = _source(objects=["Account", "Opportunity"])
    async with _guarded_client(fake) as http:
        res = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert res.docs == ()
    assert res.skipped_count == 2


async def test_rate_limit_429_retries_then_fails_typed(stub_egress: None) -> None:
    fake = FakeSalesforce()
    fake.add_user("005000000000001AAA", "alice@acme.test")
    fake.add_account("001000000000001AAA", name="Acme", owner_id="005000000000001AAA")
    # 2 transient 429s succeed on 3rd attempt
    fake.rate_limit_remaining = 2
    src = _source(objects=["Account"])
    async with _guarded_client(fake) as http:
        res = await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert len(res.docs) == 1

    # 3 consecutive 429s raise typed salesforce_rate_limited
    fake.rate_limit_remaining = 5
    async with _guarded_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.sync(src, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert exc_info.value.code == "salesforce_rate_limited"


# --- incremental sync, getDeleted & Account cascades -------------------------


async def test_incremental_sync_advances_cursor_and_reconciles_deletions(
    stub_egress: None,
) -> None:
    fake = FakeSalesforce()
    fake.add_user("005000000000001AAA", "alice@acme.test")
    opp = fake.add_opportunity(
        "006000000000001AAA",
        name="Updated Deal",
        account_id="001000000000001AAA",
        owner_id="005000000000001AAA",
        modstamp="2026-07-18T10:30:00.000+0000",
    )
    archived_kb = fake.add_knowledge(
        "ka0000000000009AAA",
        title="Retired Article",
        summary="Old",
        owner_id="005000000000001AAA",
        publish_status="Archived",
        modstamp="2026-07-18T10:35:00.000+0000",
    )
    fake.deleted_by_object["Opportunity"] = ["006000000000099AAA"]
    fake.not_replicable_objects.add("Knowledge__kav")
    fake.changed_by_object[("Opportunity", "2026-07-18T10:00:00Z")] = [opp]
    fake.changed_by_object[("Knowledge__kav", "2026-07-18T10:00:00Z")] = [archived_kb]

    cursor = (
        '{"v":1,"objects":'
        '{"Knowledge__kav":"2026-07-18T10:00:00Z","Opportunity":"2026-07-18T10:00:00Z"}}'
    )
    src = _source(objects=["Opportunity", "Knowledge__kav"])
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(src, cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        )

    assert len(pages) == 2
    assert all(p.integrity is PageIntegrity.COMPLETE for p in pages)
    assert [d.external_id for d in pages[0].upserts] == ["Opportunity:006000000000001AAA"]
    assert pages[0].deleted_external_ids == frozenset({"Opportunity:006000000000099AAA"})
    assert pages[1].deleted_external_ids == frozenset({"Knowledge__kav:ka0000000000009AAA"})

    next_state = json.loads(pages[-1].next_cursor)
    assert next_state["objects"]["Opportunity"] == "2026-07-18T10:30:00Z"
    assert next_state["objects"]["Knowledge__kav"] == "2026-07-18T10:35:00Z"


async def test_incremental_sync_account_cascade_refreshes_children_and_emits_stale_scope(
    stub_egress: None,
) -> None:
    fake = FakeSalesforce()
    fake.add_user("005000000000001AAA", "alice@acme.test")
    acc = fake.add_account(
        "001000000000001AAA",
        name="Acme Corp",
        owner_id="005000000000001AAA",
        modstamp="2026-07-18T11:05:00.000+0000",
    )
    fake.add_opportunity(
        "006000000000001AAA",
        name="Cascaded Deal",
        account_id="001000000000001AAA",
        owner_id="005000000000001AAA",
    )
    fake.add_case(
        "500000000000001AAA",
        case_number="0001043",
        subject="Cascaded Case",
        account_id="001000000000001AAA",
        owner_id="005000000000001AAA",
    )
    fake.changed_accounts["2026-07-18T11:00:00Z"] = [acc]

    cursor = (
        '{"v":1,"objects":'
        '{"Account":"2026-07-18T11:00:00Z",'
        '"Case":"2026-07-18T11:00:00Z",'
        '"Opportunity":"2026-07-18T11:00:00Z"}}'
    )
    src = _source(objects=["Account", "Opportunity", "Case"])
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(src, cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        )

    account_page = pages[0]
    assert account_page.integrity is PageIntegrity.COMPLETE
    assert "account:001000000000001AAA" in account_page.stale_scope_ids
    assert {d.external_id for d in account_page.upserts} == {
        "Account:001000000000001AAA",
        "Opportunity:006000000000001AAA",
        "Case:500000000000001AAA",
    }


async def test_incremental_sync_marks_incomplete_on_acl_error_and_budget_exhaustion(
    stub_egress: None,
) -> None:
    fake = FakeSalesforce()
    fake.add_user("005000000000001AAA", "alice@acme.test")
    acc = fake.add_account("001000000000001AAA", name="Acme", owner_id="005000000000001AAA")
    fake.changed_accounts["2026-07-18T11:00:00Z"] = [acc]
    fake.fail_shares_for.add("Account")

    cursor = '{"v":1,"objects":{"Account":"2026-07-18T11:00:00Z"}}'
    src = _source(objects=["Account"])
    async with _guarded_client(fake) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(src, cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        )
    assert pages[0].integrity is PageIntegrity.INCOMPLETE
    assert pages[0].upserts == ()

    # Budget exhaustion on child cascade
    fake2 = FakeSalesforce()
    fake2.add_user("005000000000001AAA", "alice@acme.test")
    acc2 = fake2.add_account("001000000000001AAA", name="Acme", owner_id="005000000000001AAA")
    for idx in range(_CASCADE_REFETCH_BUDGET + 1):
        fake2.add_opportunity(
            f"006{idx:012d}AAA",
            name=f"Deal {idx}",
            account_id="001000000000001AAA",
            owner_id="005000000000001AAA",
        )
    fake2.changed_accounts["2026-07-18T11:00:00Z"] = [acc2]
    cursor2 = (
        '{"v":1,"objects":{"Account":"2026-07-18T11:00:00Z","Opportunity":"2026-07-18T11:00:00Z"}}'
    )
    src2 = _source(objects=["Account", "Opportunity"])
    async with _guarded_client(fake2) as http:
        pages2 = await _drain(
            CONNECTOR.fetch_changes(src2, cursor2, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        )
    assert pages2[0].integrity is PageIntegrity.INCOMPLETE
    assert "account:001000000000001AAA" in pages2[0].stale_scope_ids


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "not-json",
        '{"v":99,"objects":{"Account":"2026-07-18T10:00:00Z"}}',
        '{"v":1,"objects":{}}',
        '{"v":1,"objects":{"Account":"not-a-timestamp"}}',
    ],
)
async def test_expired_or_malformed_cursor_raises_before_yielding(
    stub_egress: None, bad_cursor: str
) -> None:
    fake = FakeSalesforce()
    src = _source(objects=["Account"])
    async with _guarded_client(fake) as http:
        with pytest.raises(CursorExpiredError):
            await _drain(
                CONNECTOR.fetch_changes(
                    src, bad_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
                )
            )


async def test_replication_date_and_http_410_raise_cursor_expired(stub_egress: None) -> None:
    fake = FakeSalesforce()
    fake.expired_deleted_starts.add("2020-01-01T00:00:00Z")
    fake.http_410_starts.add("2020-02-01T00:00:00Z")
    src = _source(objects=["Account"])

    for ts in ("2020-01-01T00:00:00Z", "2020-02-01T00:00:00Z"):
        cursor = json.dumps({"v": 1, "objects": {"Account": ts}})
        async with _guarded_client(fake) as http:
            with pytest.raises(CursorExpiredError):
                await _drain(
                    CONNECTOR.fetch_changes(
                        src, cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
                    )
                )


# --- ACL negative tests (INV-1, INV-2) ---------------------------------------


def test_acl_negative_unexpanded_roles_territories_groups_and_unattested_users() -> None:
    raw: dict[str, object] = {
        "grants": [
            {
                "principal_type": "group",
                "principal_id": "00G000000000001AAA",
                "access_level": "Read",
            },
            {
                "principal_type": "queue",
                "principal_id": "00G000000000002AAA",
                "access_level": "Owner",
            },
            {
                "principal_type": "role",
                "principal_id": "00E000000000001AAA",
                "access_level": "Read",
            },
            {
                "principal_type": "role_and_subordinates",
                "principal_id": "00E000000000002AAA",
                "access_level": "Read",
            },
            {
                "principal_type": "territory",
                "principal_id": "0MI000000000001AAA",
                "access_level": "Edit",
            },
            {"principal_type": "domain", "domain": "acme.test", "access_level": "Read"},
            {"principal_type": "user", "email": "unattested@acme.test", "access_level": "Owner"},
            {
                "principal_type": "user",
                "email": "alice@acme.test",
                "access_level": "Read",
                "active": False,
            },
            {
                "principal_type": "user",
                "email": "alice@acme.test",
                "access_level": "Read",
                "has_read_access": False,
            },
            {
                "principal_type": "user",
                "email": "alice@acme.test",
                "access_level": "Read",
                "expirationTime": "2099-01-01T00:00:00Z",
            },
            {
                "principal_type": "user",
                "email": "alice@acme.test",
                "access_level": "Read",
                "view": "metadata",
            },
            {
                "principal_type": "user",
                "email": "alice@acme.test",
                "access_level": "None",
            },
        ]
    }
    assert map_acl(raw, DEFAULT_CTX) == frozenset()


def test_acl_cross_tenant_isolation_inv1() -> None:
    """Tenant B's attested snapshot never maps Tenant A's Salesforce user emails (INV-1)."""
    tenant_b_ctx = AclMappingContext(
        email_to_user_id={"carol@other-tenant.test": TENANT_B_USER_ID},
        evaluated_at=DEFAULT_CTX.evaluated_at,
    )
    tenant_a_record_acl: dict[str, object] = {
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
                "row_cause": "Manual",
                "direct": True,
            },
        ]
    }
    assert map_acl(tenant_a_record_acl, DEFAULT_CTX) == frozenset(
        {f"user:{ALICE_ID}", f"user:{BOB_ID}"}
    )
    assert map_acl(tenant_a_record_acl, tenant_b_ctx) == frozenset()


def test_extract_rich_text_strips_html_and_scripts() -> None:
    html = (
        "<div><p>Hello &amp; welcome</p>"
        "<ul><li>Item 1</li><li>Item 2</li></ul><style>body{}</style></div>"
    )
    extracted = extract_rich_text(html)
    assert "Hello & welcome" in extracted
    assert "- Item 1" in extracted
    assert "body{}" not in extracted
