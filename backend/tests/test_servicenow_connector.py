"""Offline test suite for the ServiceNow connector (Issue #1158, ADR-0019).

Exercises the real :class:`ServiceNowConnector`, :mod:`app.connectors.servicenow.api`,
and :mod:`app.connectors.servicenow.acl` over a scriptable ServiceNow Table API
double behind the framework's **real** host-pinned authenticated client
(:func:`app.connectors.oauth.build_authenticated_client`):

* registry auto-discovery and SDK capability surface;
* config validation & host-mismatch enforcement (INV-8);
* OAuth 2.0 spec & strict `<instance>.service-now.com` host pinning;
* full sync across ``kb_knowledge``, ``incident``, and ``change_request``
  (pagination, HTML extraction, deep links, baseline cursor, 429 retry,
  fail-closed skip on missing ACL dependencies);
* incremental sync (``sys_updated_on`` cursor, ``sys_audit_delete`` hard-delete
  reconciliation, retired KB article removal, KB-base and ``user_criteria``
  cascades, enumeration failure, budget exhaustion, incomplete metadata,
  expired cursor HTTP 410 vs transient 500);
* pure fail-closed ACL mirroring & INV-1/INV-2 negative tests (user criteria,
  ``cannot_read_user_criteria``, scripted/advanced criteria, ``match_all``
  criteria, unexpanded ``assignment_group`` & roles, deactivated users,
  cross-tenant & unauthorized isolation).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

import app.net.egress as net_egress
from app.connectors.base import (
    AclMappingContext,
    ConnectorConfigError,
    ConnectorError,
    ConnectorRun,
    CursorExpiredError,
    PageIntegrity,
    SyncPage,
    get_fetch_changes,
    get_map_acl,
    get_oauth_spec,
)
from app.connectors.oauth import EgressNotAllowedError, build_authenticated_client
from app.connectors.registry import get_connector, registered_types
from app.connectors.servicenow import CONNECTOR, ServiceNowConnector
from app.connectors.servicenow.connector import (
    _CASCADE_REFETCH_BUDGET,
    DEFAULT_INSTANCE_HOST,
    _encode_cursor,
    extract_html_text,
)
from app.core.config import Settings, get_settings
from app.domain.entities import Source, SourceStatus

ALICE_ID = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1")
BOB_ID = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb2")
EVAL_AT = datetime(2026, 7, 18, 12, 0, tzinfo=UTC)
DEFAULT_CTX = AclMappingContext(
    email_to_user_id={"alice@acme.test": ALICE_ID, "bob@acme.test": BOB_ID},
    evaluated_at=EVAL_AT,
)


class FakeServiceNow:
    """Scriptable offline ServiceNow Table API double."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.me_user_id: str | None = None
        self.kb_bases: dict[str, dict[str, Any]] = {}
        self.user_criteria: dict[str, dict[str, Any]] = {}
        self.kb_articles: dict[str, dict[str, Any]] = {}
        self.incidents: dict[str, dict[str, Any]] = {}
        self.changes: dict[str, dict[str, Any]] = {}
        self.audit_deletes: list[dict[str, Any]] = []

        # Failure / fault injection controls.
        self.fail_tables: set[str] = set()
        self.fail_kb_descendants_for: set[str] = set()
        self.fail_all_status: int | None = None
        self.rate_limit_once: bool = False
        self.rate_limit_always: bool = False
        self.expire_on_query_substring: str | None = None
        self.page_size_override: int | None = None
        self.requests: list[httpx.Request] = []

    def add_user(
        self,
        sys_id: str,
        *,
        email: str,
        name: str = "User",
        active: bool = True,
        is_me: bool = False,
    ) -> dict[str, Any]:
        row = {
            "sys_id": sys_id,
            "email": email,
            "user_name": email.split("@")[0],
            "name": name,
            "active": "true" if active else "false",
        }
        self.users[sys_id] = row
        if is_me:
            self.me_user_id = sys_id
        return row

    def add_kb_base(
        self,
        sys_id: str,
        *,
        title: str = "Knowledge Base",
        active: bool = True,
        can_read: str = "",
        cannot_read: str = "",
        updated_on: str = "2026-07-18 09:00:00",
    ) -> dict[str, Any]:
        row = {
            "sys_id": sys_id,
            "title": title,
            "active": "true" if active else "false",
            "can_read_user_criteria": can_read,
            "cannot_read_user_criteria": cannot_read,
            "sys_updated_on": updated_on,
        }
        self.kb_bases[sys_id] = row
        return row

    def add_criteria(
        self,
        sys_id: str,
        *,
        name: str = "Criteria",
        active: bool = True,
        user: str = "",
        group: str = "",
        role: str = "",
        company: str = "",
        department: str = "",
        location: str = "",
        match_all: bool = False,
        advanced: bool = False,
        script: str = "",
        updated_on: str = "2026-07-18 09:00:00",
    ) -> dict[str, Any]:
        row = {
            "sys_id": sys_id,
            "name": name,
            "active": "true" if active else "false",
            "user": user,
            "group": group,
            "role": role,
            "company": company,
            "department": department,
            "location": location,
            "match_all": "true" if match_all else "false",
            "advanced": "true" if advanced else "false",
            "script": script,
            "sys_updated_on": updated_on,
        }
        self.user_criteria[sys_id] = row
        return row

    def add_kb_article(
        self,
        sys_id: str,
        *,
        number: str,
        short_description: str,
        text: str = "<p>KB content.</p>",
        kb_base_id: str = "kb-base-1",
        kb_base_title: str = "IT Knowledge",
        workflow_state: str = "published",
        active: bool = True,
        author_id: str = "",
        can_read: str = "",
        cannot_read: str = "",
        updated_on: str = "2026-07-18 10:00:00",
    ) -> dict[str, Any]:
        row = {
            "sys_id": sys_id,
            "number": number,
            "short_description": short_description,
            "text": text,
            "kb_knowledge_base": {"value": kb_base_id, "display_value": kb_base_title},
            "kb_category": {"value": "cat-1", "display_value": "General"},
            "workflow_state": workflow_state,
            "active": "true" if active else "false",
            "author": {"value": author_id, "display_value": author_id},
            "can_read_user_criteria": can_read,
            "cannot_read_user_criteria": cannot_read,
            "sys_updated_on": updated_on,
        }
        self.kb_articles[sys_id] = row
        return row

    def add_incident(
        self,
        sys_id: str,
        *,
        number: str,
        short_description: str,
        description: str = "Incident details.",
        comments: str = "Public customer comment.",
        caller_id: str = "",
        assigned_to: str = "",
        assignment_group: str = "",
        opened_by: str = "",
        watch_list: str = "",
        state: str = "In Progress",
        active: bool = True,
        updated_on: str = "2026-07-18 10:05:00",
    ) -> dict[str, Any]:
        row = {
            "sys_id": sys_id,
            "number": number,
            "short_description": short_description,
            "description": description,
            "comments": comments,
            "state": {"value": "2", "display_value": state},
            "priority": {"value": "2", "display_value": "2 - High"},
            "urgency": {"value": "2", "display_value": "2 - Medium"},
            "impact": {"value": "2", "display_value": "2 - Medium"},
            "category": {"value": "software", "display_value": "Software"},
            "caller_id": {"value": caller_id, "display_value": caller_id},
            "assigned_to": {"value": assigned_to, "display_value": assigned_to},
            "assignment_group": {"value": assignment_group, "display_value": assignment_group},
            "opened_by": {"value": opened_by, "display_value": opened_by},
            "watch_list": watch_list,
            "active": "true" if active else "false",
            "sys_updated_on": updated_on,
        }
        self.incidents[sys_id] = row
        return row

    def add_change(
        self,
        sys_id: str,
        *,
        number: str,
        short_description: str,
        description: str = "Change details.",
        justification: str = "Required security patch.",
        implementation_plan: str = "Roll out in canary order.",
        backout_plan: str = "Revert package.",
        test_plan: str = "Run synthetic health checks.",
        comments: str = "CAB approved.",
        requested_by: str = "",
        assigned_to: str = "",
        assignment_group: str = "",
        opened_by: str = "",
        watch_list: str = "",
        updated_on: str = "2026-07-18 10:06:00",
    ) -> dict[str, Any]:
        row = {
            "sys_id": sys_id,
            "number": number,
            "short_description": short_description,
            "description": description,
            "justification": justification,
            "implementation_plan": implementation_plan,
            "backout_plan": backout_plan,
            "test_plan": test_plan,
            "comments": comments,
            "state": {"value": "-2", "display_value": "Scheduled"},
            "type": {"value": "normal", "display_value": "Normal"},
            "risk": {"value": "3", "display_value": "Moderate"},
            "priority": {"value": "3", "display_value": "3 - Moderate"},
            "requested_by": {"value": requested_by, "display_value": requested_by},
            "assigned_to": {"value": assigned_to, "display_value": assigned_to},
            "assignment_group": {"value": assignment_group, "display_value": assignment_group},
            "opened_by": {"value": opened_by, "display_value": opened_by},
            "watch_list": watch_list,
            "active": "true",
            "sys_updated_on": updated_on,
        }
        self.changes[sys_id] = row
        return row

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)

        if self.rate_limit_always:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "rate_limited"})
        if self.rate_limit_once:
            self.rate_limit_once = False
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "rate_limited"})
        if self.fail_all_status is not None:
            return httpx.Response(self.fail_all_status, json={"error": {"message": "fault"}})

        table = request.url.path.rsplit("/api/now/table/", 1)[-1]
        query = request.url.params.get("sysparm_query", "")
        offset = int(request.url.params.get("sysparm_offset", "0"))
        limit = int(request.url.params.get("sysparm_limit", "100"))
        if self.page_size_override is not None:
            limit = min(limit, self.page_size_override)

        if self.expire_on_query_substring and self.expire_on_query_substring in query:
            return httpx.Response(410, json={"error": {"message": "cursor expired"}})
        if table in self.fail_tables:
            return httpx.Response(500, json={"error": {"message": f"{table} failed"}})

        if table == "sys_user":
            if "gs.getUserName()" in query:
                rows = [self.users[self.me_user_id]] if self.me_user_id in self.users else []
                return self._paginate(rows, offset=offset, limit=limit)
            rows = self._filter_by_sys_id_in(list(self.users.values()), query)
            return self._paginate(rows, offset=offset, limit=limit)

        if table == "sys_audit_delete":
            since = self._extract_since(query, "sys_created_on>=")
            rows = [
                row
                for row in self.audit_deletes
                if since is None or str(row.get("sys_created_on", "")) >= since
            ]
            return self._paginate(rows, offset=offset, limit=limit)

        if table == "kb_knowledge_base":
            rows = self._filter_by_sys_id_in(list(self.kb_bases.values()), query)
            since = self._extract_since(query, "sys_updated_on>=")
            if since is not None:
                rows = [r for r in rows if str(r.get("sys_updated_on", "")) >= since]
            elif "active=true" in query:
                rows = [r for r in rows if r.get("active") == "true"]
            return self._paginate(rows, offset=offset, limit=limit)

        if table == "user_criteria":
            rows = self._filter_by_sys_id_in(list(self.user_criteria.values()), query)
            since = self._extract_since(query, "sys_updated_on>=")
            if since is not None:
                rows = [r for r in rows if str(r.get("sys_updated_on", "")) >= since]
            return self._paginate(rows, offset=offset, limit=limit)

        if table == "kb_knowledge":
            for kb_id in self.fail_kb_descendants_for:
                if f"kb_knowledge_base={kb_id}" in query:
                    return httpx.Response(500, json={"error": {"message": "descendants failed"}})
            rows = list(self.kb_articles.values())
            if "kb_knowledge_base=" in query:
                kb_id = query.split("kb_knowledge_base=", 1)[1].split("^", 1)[0]
                rows = [
                    r
                    for r in rows
                    if (
                        r.get("kb_knowledge_base", {}).get("value")
                        if isinstance(r.get("kb_knowledge_base"), dict)
                        else r.get("kb_knowledge_base")
                    )
                    == kb_id
                ]
            if "kb_knowledge_baseIN" in query:
                allowed_bases = set(
                    query.split("kb_knowledge_baseIN", 1)[1].split("^", 1)[0].split(",")
                )
                rows = [
                    r
                    for r in rows
                    if (
                        r.get("kb_knowledge_base", {}).get("value")
                        if isinstance(r.get("kb_knowledge_base"), dict)
                        else r.get("kb_knowledge_base")
                    )
                    in allowed_bases
                ]
            if "can_read_user_criteriaLIKE" in query:
                cid = query.split("can_read_user_criteriaLIKE", 1)[1].split("^", 1)[0]
                rows = [
                    r
                    for r in rows
                    if cid in str(r.get("can_read_user_criteria", ""))
                    or cid in str(r.get("cannot_read_user_criteria", ""))
                ]
            if "workflow_state=published" in query:
                rows = [
                    r
                    for r in rows
                    if r.get("workflow_state") == "published" and r.get("active") == "true"
                ]
            since = self._extract_since(query, "sys_updated_on>=")
            if since is not None:
                rows = [r for r in rows if str(r.get("sys_updated_on", "")) >= since]
            return self._paginate(rows, offset=offset, limit=limit)

        if table == "incident":
            rows = list(self.incidents.values())
            since = self._extract_since(query, "sys_updated_on>=")
            if since is not None:
                rows = [r for r in rows if str(r.get("sys_updated_on", "")) >= since]
            return self._paginate(rows, offset=offset, limit=limit)

        if table == "change_request":
            rows = list(self.changes.values())
            since = self._extract_since(query, "sys_updated_on>=")
            if since is not None:
                rows = [r for r in rows if str(r.get("sys_updated_on", "")) >= since]
            return self._paginate(rows, offset=offset, limit=limit)

        return httpx.Response(404, json={"error": "unrouted"})

    @staticmethod
    def _filter_by_sys_id_in(rows: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
        if "sys_idIN" not in query:
            return rows
        ids = set(query.split("sys_idIN", 1)[1].split("^", 1)[0].split(","))
        return [r for r in rows if r.get("sys_id") in ids]

    @staticmethod
    def _extract_since(query: str, prefix: str) -> str | None:
        if prefix not in query:
            return None
        return query.split(prefix, 1)[1].split("^", 1)[0]

    @staticmethod
    def _paginate(rows: list[dict[str, Any]], *, offset: int, limit: int) -> httpx.Response:
        page = rows[offset : offset + limit]
        return httpx.Response(
            200,
            content=json.dumps({"result": page}),
            headers={
                "content-type": "application/json",
                "X-Total-Count": str(len(rows)),
            },
        )


def _source(config: dict[str, object] | None = None) -> Source:
    now = datetime.now(UTC)
    validated = CONNECTOR.validate_config(dict(config or {}))
    return Source(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        type="servicenow",
        config=validated,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


@asynccontextmanager
async def _guarded_client(
    fake: FakeServiceNow, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "199.91.138.10")
    monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
    spec = CONNECTOR.oauth_spec()
    client = build_authenticated_client(
        spec,
        access_token="sn-test-access-token",
        timeout=5.0,
        inner_transport=httpx.MockTransport(fake.handler),
    )
    try:
        yield client
    finally:
        await client.aclose()


async def _drain(pages: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in pages]


# --- registration & SDK surface ----------------------------------------------


def test_servicenow_auto_discovers_with_all_sdk_capabilities() -> None:
    assert "servicenow" in registered_types()
    connector = get_connector("servicenow")
    assert connector is CONNECTOR
    assert connector is ServiceNowConnector
    assert get_oauth_spec(connector) is not None
    assert get_fetch_changes(connector) is not None
    assert get_map_acl(connector) is not None


# --- config validation & OAuth host pinning ----------------------------------


def test_validate_config_defaults_and_normalization() -> None:
    assert CONNECTOR.validate_config({}) == {
        "tables": ["kb_knowledge", "incident", "change_request"],
        "include_comments": True,
    }
    normalized = CONNECTOR.validate_config(
        {
            "instance_host": "  ACME.Service-Now.COM ",
            "tables": ["incident", "kb_knowledge", "incident"],
            "kb_base_ids": ["kb1", "kb2", "kb1"],
            "include_comments": False,
            "collection_id": "ignored-by-normalized-output",
        }
    )
    assert normalized == {
        "instance_host": "acme.service-now.com",
        "tables": ["incident", "kb_knowledge"],
        "kb_base_ids": ["kb1", "kb2"],
        "include_comments": False,
    }


@pytest.mark.parametrize(
    "bad_config",
    [
        {"instance_host": ""},
        {"instance_host": "https://acme.service-now.com"},
        {"instance_host": "acme.service-now.com/api"},
        {"instance_host": "acme.service-now.com:443"},
        {"instance_host": "user@acme.service-now.com"},
        {"instance_host": "*.service-now.com"},
        {"instance_host": "evil.example.com"},
        {"instance_host": "service-now.com"},
        {"tables": []},
        {"tables": "incident"},
        {"tables": ["sys_user"]},
        {"tables": ["sys_audit_delete"]},
        {"kb_base_ids": "kb-1"},
        {"kb_base_ids": ["kb-1^OR1=1"]},
        {"include_comments": "true"},
        {"extra_unexpected": 1},
    ],
)
def test_validate_config_rejects_malformed_inputs(bad_config: dict[str, object]) -> None:
    with pytest.raises(ConnectorConfigError):
        CONNECTOR.validate_config(bad_config)


def test_oauth_spec_pins_configured_instance_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERVICENOW_INSTANCE_HOST", "Acme-Prod.service-now.com")
    monkeypatch.setenv("SERVICENOW_OAUTH_CLIENT_ID", "sn-client-id")
    monkeypatch.setenv("SERVICENOW_OAUTH_CLIENT_SECRET", "sn-client-secret")
    get_settings.cache_clear()
    try:
        spec = CONNECTOR.oauth_spec()
        assert spec.authorize_url == "https://acme-prod.service-now.com/oauth_auth.do"
        assert spec.token_url == "https://acme-prod.service-now.com/oauth_token.do"
        assert spec.allowed_hosts == ("acme-prod.service-now.com",)
        assert spec.client_id == "sn-client-id"
        assert spec.client_secret == "sn-client-secret"
        assert spec.scopes == ("useraccount",)

        # Matching host validates cleanly; mismatched host is rejected.
        assert (
            CONNECTOR.validate_config({"instance_host": "acme-prod.service-now.com"})[
                "instance_host"
            ]
            == "acme-prod.service-now.com"
        )
        with pytest.raises(ConnectorConfigError) as exc_info:
            CONNECTOR.validate_config({"instance_host": "other.service-now.com"})
        assert exc_info.value.code == "instance_host_mismatch"
    finally:
        get_settings.cache_clear()


def test_settings_rejects_invalid_servicenow_instance_host() -> None:
    with pytest.raises(ValidationError, match="SERVICENOW_INSTANCE_HOST"):
        Settings(SERVICENOW_INSTANCE_HOST="https://evil.example.com")  # type: ignore[call-arg]


async def test_guarded_client_blocks_off_allowlist_host(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeServiceNow()
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(EgressNotAllowedError):
            await http.get("https://evil.service-now.com/api/now/table/incident")
    assert fake.requests == []


async def test_health_and_fetch_account_email(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeServiceNow()
    fake.add_user("u-admin", email="admin@acme.test", is_me=True)
    async with _guarded_client(fake, monkeypatch) as http:
        email = await CONNECTOR.fetch_account_email(http)
        assert email == "admin@acme.test"

        health = await CONNECTOR.health(_source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert health.healthy is True
        assert health.detail == "admin@acme.test"

        fake.fail_all_status = 503
        unhealthy = await CONNECTOR.health(
            _source(), ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        )
        assert unhealthy.healthy is False
        assert unhealthy.detail == "ConnectorError"


# --- full sync ---------------------------------------------------------------


async def test_full_sync_indexes_kb_incidents_and_changes_with_deep_links_and_acls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeServiceNow()
    fake.add_user("u-alice", email="alice@acme.test", name="Alice")
    fake.add_user("u-bob", email="bob@acme.test", name="Bob")
    fake.add_user("u-mallory", email="mallory@acme.test", name="Mallory")
    fake.add_user("u-inactive", email="alice@acme.test", name="Old Alice", active=False)

    fake.add_kb_base("kb-pub", title="Public IT KB")
    fake.add_kb_base("kb-priv", title="Security KB", can_read="uc-alice")
    fake.add_criteria("uc-alice", user="u-alice,u-mallory")

    fake.add_kb_article(
        "art-pub",
        number="KB0010001",
        short_description="Password Reset Guide",
        text=(
            "<h1>Reset</h1><script>alert(1)</script>"
            "<p>Use the SSO portal.</p><ul><li>Step 1</li></ul>"
        ),
        kb_base_id="kb-pub",
        kb_base_title="Public IT KB",
    )
    fake.add_kb_article(
        "art-priv",
        number="KB0010002",
        short_description="Incident Response Playbook",
        text="<p>Escalate to SOC immediately.</p>",
        kb_base_id="kb-priv",
        kb_base_title="Security KB",
    )
    fake.add_kb_article(
        "art-draft",
        number="KB0010003",
        short_description="Unpublished Draft",
        text="<p>Draft only.</p>",
        kb_base_id="kb-pub",
        workflow_state="draft",
    )

    fake.add_incident(
        "inc-1",
        number="INC0010042",
        short_description="VPN gateway unreachable",
        description="Users in US-East cannot connect.",
        comments="Failover initiated.",
        caller_id="u-alice",
        assigned_to="u-bob",
        assignment_group="grp-netops",
        watch_list="mallory@acme.test",
    )
    fake.add_incident(
        "inc-group-only",
        number="INC0010043",
        short_description="Group-only ticket",
        assignment_group="grp-sec",
    )
    fake.add_change(
        "chg-1",
        number="CHG0010099",
        short_description="Upgrade core router firmware",
        requested_by="u-alice",
        assignment_group="grp-netops",
    )

    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(
            _source({"instance_host": DEFAULT_INSTANCE_HOST}),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert result.baseline_cursor is not None
    assert result.skipped_count == 0
    by_ext = {doc.external_id: doc for doc in result.docs}
    assert set(by_ext) == {
        "kb_knowledge:art-pub",
        "kb_knowledge:art-priv",
        "incident:inc-1",
        "incident:inc-group-only",
        "change_request:chg-1",
    }

    # Public KB article: cleaned HTML (no <script>), canonical kb_view deep link, tenant ACL.
    pub = by_ext["kb_knowledge:art-pub"]
    assert pub.title == "KB0010001: Password Reset Guide"
    assert pub.url == f"https://{DEFAULT_INSTANCE_HOST}/kb_view.do?sysparm_article=KB0010001"
    assert "alert(1)" not in pub.text
    assert "Use the SSO portal." in pub.text
    assert pub.acl is not None
    assert pub.acl.principals == frozenset({"tenant"})
    assert "kb_base:kb-pub" in pub.acl.scope_ids

    # Private KB article: attested Alice only (unattested Mallory excluded).
    priv = by_ext["kb_knowledge:art-priv"]
    assert priv.acl is not None
    assert priv.acl.principals == frozenset({f"user:{ALICE_ID}"})
    assert {"kb_base:kb-priv", "user_criteria:uc-alice"} <= priv.acl.scope_ids

    # Incident: caller (Alice) + assigned_to (Bob); assignment_group & unattested watch_list denied.
    inc = by_ext["incident:inc-1"]
    assert inc.url == f"https://{DEFAULT_INSTANCE_HOST}/nav_to.do?uri=incident.do?sys_id=inc-1"
    assert "Failover initiated." in inc.text
    assert inc.acl is not None
    assert inc.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})

    # Group-only incident: fails closed to empty principal set (INV-2).
    grp_inc = by_ext["incident:inc-group-only"]
    assert grp_inc.acl is not None
    assert grp_inc.acl.principals == frozenset()

    # Change request: requested_by (Alice) + plans + deep link.
    chg = by_ext["change_request:chg-1"]
    assert (
        chg.url == f"https://{DEFAULT_INSTANCE_HOST}/nav_to.do?uri=change_request.do?sys_id=chg-1"
    )
    assert "Implementation Plan" in chg.text
    assert chg.acl is not None
    assert chg.acl.principals == frozenset({f"user:{ALICE_ID}"})


async def test_full_sync_pagination_and_429_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeServiceNow()
    fake.add_user("u-alice", email="alice@acme.test")
    for idx in range(5):
        fake.add_incident(
            f"inc-{idx}",
            number=f"INC000{idx}",
            short_description=f"Issue {idx}",
            caller_id="u-alice",
        )
    fake.page_size_override = 2
    fake.rate_limit_once = True

    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(
            _source({"tables": ["incident"], "include_comments": False}),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert len(result.docs) == 5
    assert all("Public customer comment." not in doc.text for doc in result.docs)


async def test_rate_limit_exhaustion_raises_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeServiceNow()
    fake.rate_limit_always = True
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.sync(
                _source({"tables": ["incident"]}),
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
    assert exc_info.value.code == "servicenow_rate_limited"


async def test_full_sync_skips_kb_article_when_user_criteria_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0019 §2 fail closed: missing criteria skips article instead of emitting open."""
    fake = FakeServiceNow()
    fake.add_kb_base("kb-1", can_read="uc-missing")
    fake.add_kb_article(
        "art-1",
        number="KB001",
        short_description="Protected Article",
        kb_base_id="kb-1",
    )

    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(
            _source({"tables": ["kb_knowledge"]}),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    assert result.docs == ()
    assert result.skipped_count == 1


# --- incremental sync, deletions & cascades ----------------------------------


async def test_incremental_sync_replays_updates_audit_deletes_and_retired_kb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeServiceNow()
    fake.add_user("u-alice", email="alice@acme.test")
    fake.add_kb_base("kb-1", updated_on="2026-07-18 08:00:00")
    fake.add_kb_article(
        "art-updated",
        number="KB0010",
        short_description="Updated KB",
        kb_base_id="kb-1",
        updated_on="2026-07-18 10:15:00",
    )
    fake.add_kb_article(
        "art-retired",
        number="KB0011",
        short_description="Retired KB",
        kb_base_id="kb-1",
        workflow_state="retired",
        updated_on="2026-07-18 10:16:00",
    )
    fake.add_incident(
        "inc-updated",
        number="INC0020",
        short_description="Updated Incident",
        caller_id="u-alice",
        updated_on="2026-07-18 10:17:00",
    )
    fake.audit_deletes.append(
        {
            "sys_id": "del-99",
            "tablename": "change_request",
            "documentkey": "chg-deleted",
            "sys_created_on": "2026-07-18 10:18:00",
        }
    )

    cursor = _encode_cursor("2026-07-18T10:00:00Z")
    async with _guarded_client(fake, monkeypatch) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source(),
                cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert {doc.external_id for doc in page.upserts} == {
        "kb_knowledge:art-updated",
        "incident:inc-updated",
    }
    assert page.deleted_external_ids == frozenset(
        {"kb_knowledge:art-retired", "change_request:chg-deleted"}
    )
    assert page.next_cursor == _encode_cursor("2026-07-18T10:18:00Z")


async def test_incremental_sync_user_criteria_change_cascades_to_articles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeServiceNow()
    fake.add_user("u-alice", email="alice@acme.test")
    fake.add_kb_base("kb-1", updated_on="2026-07-18 08:00:00")
    fake.add_criteria("uc-sec", user="u-alice", updated_on="2026-07-18 10:30:00")
    fake.add_kb_article(
        "art-scoped",
        number="KB0055",
        short_description="Scoped Article",
        kb_base_id="kb-1",
        can_read="uc-sec",
        updated_on="2026-07-18 08:00:00",
    )

    cursor = _encode_cursor("2026-07-18T10:00:00Z")
    async with _guarded_client(fake, monkeypatch) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source({"tables": ["kb_knowledge"]}),
                cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert "user_criteria:uc-sec" in page.stale_scope_ids
    assert [doc.external_id for doc in page.upserts] == ["kb_knowledge:art-scoped"]
    assert page.upserts[0].acl is not None
    assert page.upserts[0].acl.principals == frozenset({f"user:{ALICE_ID}"})


async def test_incremental_sync_cascade_enumeration_failure_and_budget_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Enumeration failure -> INCOMPLETE
    fake_err = FakeServiceNow()
    fake_err.add_kb_base("kb-sec", updated_on="2026-07-18 10:30:00")
    fake_err.fail_kb_descendants_for.add("kb-sec")
    cursor = _encode_cursor("2026-07-18T10:00:00Z")
    async with _guarded_client(fake_err, monkeypatch) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                _source({"tables": ["kb_knowledge"]}),
                cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )
    assert pages[0].integrity is PageIntegrity.INCOMPLETE
    assert "kb_base:kb-sec" in pages[0].stale_scope_ids

    # 2. Budget exhaustion -> INCOMPLETE
    fake_big = FakeServiceNow()
    fake_big.add_kb_base("kb-big", updated_on="2026-07-18 10:30:00")
    for idx in range(_CASCADE_REFETCH_BUDGET + 2):
        fake_big.add_kb_article(
            f"art-{idx}",
            number=f"KB{idx:05d}",
            short_description=f"Article {idx}",
            kb_base_id="kb-big",
            updated_on="2026-07-18 08:00:00",
        )
    async with _guarded_client(fake_big, monkeypatch) as http:
        pages_big = await _drain(
            CONNECTOR.fetch_changes(
                _source({"tables": ["kb_knowledge"]}),
                cursor,
                ConnectorRun(http=http, acl_context=DEFAULT_CTX),
            )
        )
    assert pages_big[0].integrity is PageIntegrity.INCOMPLETE


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "not-json",
        "{}",
        '{"v":2,"since":"2026-07-18T10:00:00Z"}',
        '{"v":1,"since":"not-a-timestamp"}',
    ],
)
async def test_incremental_sync_rejects_malformed_cursor_before_yielding(
    bad_cursor: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeServiceNow()
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(CursorExpiredError):
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(),
                    bad_cursor,
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )
    assert fake.requests == []


async def test_incremental_sync_http_410_vs_transient_500(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeServiceNow()
    fake.expire_on_query_substring = "2020-01-01 00:00:00"
    async with _guarded_client(fake, monkeypatch) as http:
        with pytest.raises(CursorExpiredError):
            await _drain(
                CONNECTOR.fetch_changes(
                    _source(),
                    _encode_cursor("2020-01-01T00:00:00Z"),
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )

        fake.expire_on_query_substring = None
        fake.fail_tables.add("incident")
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(
                CONNECTOR.fetch_changes(
                    _source({"tables": ["incident"]}),
                    _encode_cursor("2026-07-18T10:00:00Z"),
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )
        assert not isinstance(exc_info.value, CursorExpiredError)
        assert exc_info.value.code == "servicenow_api_error"


# --- ACL mirroring & INV-2 negative tests ------------------------------------


async def test_kb_article_user_criteria_overrides_base_and_enforces_cannot_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeServiceNow()
    fake.add_user("u-alice", email="alice@acme.test")
    fake.add_user("u-bob", email="bob@acme.test")

    # KB base allows both Alice and Bob, but article restricts to Alice only.
    fake.add_kb_base("kb-shared", can_read="uc-both")
    fake.add_criteria("uc-both", user="u-alice,u-bob")
    fake.add_criteria("uc-alice-only", user="u-alice")
    fake.add_criteria("uc-deny-bob", user="u-bob")
    fake.add_criteria("uc-deny-group", group="grp-contractors")
    fake.add_criteria("uc-scripted", user="u-alice", advanced=True, script="answer = true;")
    fake.add_criteria("uc-match-all", user="u-alice", group="grp-eng", match_all=True)

    fake.add_kb_article(
        "art-direct",
        number="KB1",
        short_description="Article overriding KB base",
        kb_base_id="kb-shared",
        can_read="uc-alice-only",
    )
    fake.add_kb_article(
        "art-cannot-user",
        number="KB2",
        short_description="Article excluding Bob",
        kb_base_id="kb-shared",
        cannot_read="uc-deny-bob",
    )
    fake.add_kb_article(
        "art-cannot-group",
        number="KB3",
        short_description="Article excluding unexpanded group",
        kb_base_id="kb-shared",
        cannot_read="uc-deny-group",
    )
    fake.add_kb_article(
        "art-scripted",
        number="KB4",
        short_description="Article with scripted criteria",
        kb_base_id="kb-shared",
        can_read="uc-scripted",
    )
    fake.add_kb_article(
        "art-match-all",
        number="KB5",
        short_description="Article with match_all unexpanded group",
        kb_base_id="kb-shared",
        can_read="uc-match-all",
    )

    async with _guarded_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(
            _source({"tables": ["kb_knowledge"]}),
            ConnectorRun(http=http, acl_context=DEFAULT_CTX),
        )

    by_ext = {doc.external_id: doc for doc in result.docs}
    assert by_ext["kb_knowledge:art-direct"].acl is not None
    assert by_ext["kb_knowledge:art-direct"].acl.principals == frozenset({f"user:{ALICE_ID}"})

    assert by_ext["kb_knowledge:art-cannot-user"].acl is not None
    assert by_ext["kb_knowledge:art-cannot-user"].acl.principals == frozenset({f"user:{ALICE_ID}"})

    # Unexpanded deny group, scripted criteria, and match_all with unexpanded group all fail closed.
    for ext_id in (
        "kb_knowledge:art-cannot-group",
        "kb_knowledge:art-scripted",
        "kb_knowledge:art-match-all",
    ):
        acl = by_ext[ext_id].acl
        assert acl is not None
        assert acl.principals == frozenset(), f"{ext_id} must fail closed"


def test_html_extractor_preserves_structure_and_strips_scripts() -> None:
    html = (
        "<h1>Title</h1><style>.x{color:red}</style>"
        "<p>Paragraph one.</p>"
        "<table><tr><th>Key</th><th>Val</th></tr><tr><td>Env</td><td>Prod</td></tr></table>"
        "<script>evil()</script>"
    )
    cleaned = extract_html_text(html)
    assert "# Title" in cleaned
    assert "Paragraph one." in cleaned
    assert "Key | Val" in cleaned
    assert "Env | Prod" in cleaned
    assert "evil()" not in cleaned
    assert "color:red" not in cleaned
