"""Approved connector & MCP server recommendations (spec 0058, issue #1018).

``POST /api/v1/recommendations/integrations`` ranks the **approved** connector
types and the caller's own **enabled, ready** MCP servers for a described task
using deterministic capability / keyword / tool-schema matching. Covered here,
end-to-end against the real FastAPI app over offline SQLite, plus the pure
matching rules:

* connector matching, ranking, reasons, scopes and the
  ``connected`` / ``available`` / ``admin_required`` vocabulary (incl. revoked and
  failed connections, which are never reported as connected);
* MCP matching on tool names / descriptions / input-schema properties, with the
  tenant's effective tool policy applied (disabled tools ignored, approval-gated
  tools reported ``admin_required``);
* exclusion of unapproved connectors (no deployment OAuth app) and of disabled,
  pending and errored MCP servers (#575);
* INV-1 / INV-2: another tenant's and another user's MCP servers never leak; an
  invisible ``connected_source_ids`` entry is a 404 with a durable denial;
* INV-4: no / bad bearer → 401;  INV-8: empty / blank / oversized task and other
  malformed input → 422;
* INV-6: every success emits ``integration.recommended`` with a task hash —
  never the task text;
* no credential, endpoint URL or secret hint ever appears in a response, and the
  endpoint makes no network call (URLs in the task are never probed);
* the response validates against ``contracts/openapi.yaml``.
"""

from __future__ import annotations

import hashlib
import socket
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db_session
from app.auth import hash_password
from app.connectors.oauth import REAUTHORIZE_REQUIRED
from app.connectors.registry import get_connector, registered_types
from app.core.config import get_settings
from app.db.repositories import (
    AuditEventRepository,
    McpServerRepository,
    SourceRepository,
    TenantRepository,
    TenantToolPolicyRepository,
    UserRepository,
)
from app.domain.audit import AuditAction
from app.domain.entities import McpServerStatus, Role, SourceStatus
from app.domain.integration_recommendations import (
    CONNECTOR_CATALOG,
    McpServerCandidate,
    McpToolCandidate,
    analyze_task,
    match_connector,
    match_mcp_server,
    stem,
)
from tests._audit_helpers import RecordingDurableAuditTransactions
from tests._db_helpers import copy_sqlite_schema

import app.db.models  # noqa: F401  isort: skip — register tables on Base.metadata

_PASSWORD = "devpassword"
_URL = "/api/v1/recommendations/integrations"

# Synthetic deployment OAuth registrations (test-only values, not secrets).
_JIRA_ENV = {
    "JIRA_OAUTH_CLIENT_ID": "suite-only-jira-client",
    "JIRA_OAUTH_CLIENT_SECRET": "suite-only-jira-secret-value",
}
_SLACK_ENV = {
    "SLACK_OAUTH_CLIENT_ID": "suite-only-slack-client",
    "SLACK_OAUTH_CLIENT_SECRET": "suite-only-slack-secret-value",
}
_MCP_SECRET_HINT = "****hint-9f3e"


class _Seeded:
    def __init__(self, **ids: uuid.UUID) -> None:
        self.tenant_a = ids["tenant_a"]
        self.tenant_b = ids["tenant_b"]
        self.admin_a = ids["admin_a"]
        self.member_a = ids["member_a"]
        self.bob_a = ids["bob_a"]
        self.carol_b = ids["carol_b"]


# --- Fixtures ----------------------------------------------------------------


@pytest.fixture(autouse=True)
def _deployment_oauth(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Jira is an approved managed connector here; Slack is NOT (no OAuth app).

    Google Drive is approved by the suite-wide conftest registration. Settings are
    re-read after the env change and reset afterwards so nothing leaks.
    """
    for key, value in _JIRA_ENV.items():
        monkeypatch.setenv(key, value)
    for key in _SLACK_ENV:
        monkeypatch.setenv(key, "")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest_asyncio.fixture
async def sessionmaker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as seed:
            tenant_a = await TenantRepository(seed).create(name="Acme")
            tenant_b = await TenantRepository(seed).create(name="Globex")
            admin_a = await UserRepository(seed, tenant_a.id).create(
                email="admin@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.ADMIN],
            )
            member_a = await UserRepository(seed, tenant_a.id).create(
                email="member@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            bob_a = await UserRepository(seed, tenant_a.id).create(
                email="bob@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            carol_b = await UserRepository(seed, tenant_b.id).create(
                email="carol@globex.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            await seed.commit()
        factory.lumen_seeded = _Seeded(  # type: ignore[attr-defined]
            tenant_a=tenant_a.id,
            tenant_b=tenant_b.id,
            admin_a=admin_a.id,
            member_a=member_a.id,
            bob_a=bob_a.id,
            carol_b=carol_b.id,
        )
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def seeded(sessionmaker: async_sessionmaker[AsyncSession]) -> _Seeded:
    return sessionmaker.lumen_seeded  # type: ignore[attr-defined, no-any-return]


@pytest.fixture
def app(sessionmaker: async_sessionmaker[AsyncSession]) -> Iterator[FastAPI]:
    application = create_app_for_tests()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with sessionmaker() as session:
            yield session

    application.dependency_overrides[get_db_session] = _override_session
    yield application
    application.dependency_overrides.clear()


def create_app_for_tests() -> FastAPI:
    from app.main import create_app

    return create_app()


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


async def _login(client: AsyncClient, email: str) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": _PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _recommend(
    client: AsyncClient, headers: dict[str, str], task: str, **extra: object
) -> dict[str, object]:
    resp = await client.post(_URL, headers=headers, json={"task": task, **extra})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert isinstance(body, dict)
    return body


def _items(body: dict[str, object]) -> list[dict[str, object]]:
    items = body["items"]
    assert isinstance(items, list)
    return items


def _find(body: dict[str, object], kind: str, item_id: str) -> dict[str, object] | None:
    for item in _items(body):
        if item["kind"] == kind and item["id"] == item_id:
            return item
    return None


async def _add_source(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    source_type: str,
    status: SourceStatus,
    last_error: str | None = None,
    config: dict[str, object] | None = None,
) -> uuid.UUID:
    async with sessionmaker() as session:
        repo = SourceRepository(session, tenant_id)
        source = await repo.create(
            owner_id=owner_id, type=source_type, config=config or {}, status=status
        )
        if last_error is not None:
            await repo.update_status(
                source.id, status=status, last_error=last_error, set_last_error=True
            )
        await session.commit()
        return source.id


async def _add_mcp_server(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    name: str,
    tools: list[dict[str, object]],
    status: McpServerStatus = McpServerStatus.READY,
    enabled: bool = True,
    endpoint_url: str = "https://mcp.internal.example/acme-secret-path",
) -> uuid.UUID:
    async with sessionmaker() as session:
        repo = McpServerRepository(session, tenant_id)
        server = await repo.create(
            owner_id=owner_id,
            name=name,
            transport="streamable_http",
            endpoint_url=endpoint_url,
            auth_secret_ref=None,
            secret_hint=_MCP_SECRET_HINT,
        )
        await repo.update_health(
            server.id,
            status=status,
            last_health_at=None,
            last_error=None if status is McpServerStatus.READY else "probe failed",
            discovered_tools=tools,
        )
        if not enabled:
            await repo.update(server.id, enabled=False)
        await session.commit()
        return server.id


def _tool(
    name: str, description: str, *, read_only: bool, props: tuple[str, ...] = ()
) -> dict[str, object]:
    return {
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": {p: {"type": "string"} for p in props},
        },
        "read_only": read_only,
    }


def _slug(server_id: uuid.UUID) -> str:
    return f"srv-{server_id.hex[:12]}"


_GITHUB_TOOLS = [
    _tool(
        "search_issues",
        "Search GitHub issues and pull requests by keyword.",
        read_only=True,
        props=("repository", "label"),
    ),
    _tool("create_issue", "Open a new GitHub issue.", read_only=False, props=("title", "body")),
]


# --- Pure matching rules (domain) -------------------------------------------


def test_tokenizer_splits_cases_drops_stopwords_and_stems_plurals() -> None:
    tokens = analyze_task("Summarize the open JIRA tickets & listPullRequests in repositories")
    assert "jira" in tokens.raw
    assert {"ticket", "pull", "request", "repository"} <= tokens.stems
    assert "the" not in tokens.raw and "in" not in tokens.raw
    assert stem("issues") == "issue"
    assert stem("repositories") == "repository"
    assert stem("status") == "status"  # not over-stemmed
    assert stem("class") == "class"


def test_urls_in_the_task_are_only_tokenized() -> None:
    tokens = analyze_task("import https://169.254.169.254/latest/meta-data into a wiki")
    assert {"https", "latest", "meta", "data", "wiki"} <= tokens.raw


def test_catalog_only_names_registered_connectors_and_is_complete() -> None:
    """A stale entry fails here; an uncatalogued connector is simply never recommended."""
    assert set(CONNECTOR_CATALOG) <= registered_types()
    for connector_type, entry in CONNECTOR_CATALOG.items():
        assert entry.type == connector_type
        assert get_connector(connector_type).name == connector_type
        assert entry.name and entry.publisher and entry.purpose
        assert entry.capabilities, connector_type
        assert all(cap.label and cap.keywords for cap in entry.capabilities)


def test_connector_match_scores_brand_names_above_keywords_deterministically() -> None:
    tokens = analyze_task("triage Jira bugs for the sprint")
    jira = match_connector(CONNECTOR_CATALOG["jira"], tokens)
    gdrive = match_connector(CONNECTOR_CATALOG["gdrive"], tokens)
    assert jira is not None and gdrive is None
    assert jira.score == 4 + 2  # brand name + {bug, sprint}
    assert jira.matched_capabilities == ("issue tracking",)
    assert match_connector(CONNECTOR_CATALOG["jira"], tokens) == jira


def test_mcp_match_uses_tool_names_descriptions_and_schema_properties() -> None:
    server = McpServerCandidate(
        id="s1",
        name="Engineering tools",
        tools=(
            McpToolCandidate(
                name="mcp:srv-1:lookup_order",
                raw_name="lookup_order",
                description="Fetch the shipment status of an order",
                schema_properties=("tracking_number",),
                usable_now=True,
            ),
            McpToolCandidate(
                name="mcp:srv-1:get_weather",
                raw_name="get_weather",
                description="Weather forecast",
                schema_properties=("city",),
                usable_now=True,
            ),
        ),
    )
    match = match_mcp_server(server, analyze_task("where is the shipment for tracking 12"))
    assert match is not None
    assert [t.raw_name for t in match.matched_tools] == ["lookup_order"]
    assert match.score == 2  # shipment (description) + tracking (schema)
    # Generic API verbs never match on their own.
    assert match_mcp_server(server, analyze_task("get the list")) is None


# --- Connector recommendations ----------------------------------------------


async def test_member_gets_approved_connector_with_reason_scopes_and_admin_required(
    client: AsyncClient, seeded: _Seeded
) -> None:
    headers = await _login(client, "member@acme.test")
    body = await _recommend(client, headers, "Summarize open Jira tickets in the current sprint")
    items = _items(body)
    assert items, body
    top = items[0]
    assert top["kind"] == "connector"
    assert top["id"] == "jira"
    assert top["name"] == "Jira"
    assert top["publisher"] == "Atlassian"
    assert top["purpose"]
    assert top["already_connected"] is False
    assert top["approval_status"] == "admin_required"
    assert top["connection_issue"] is None
    assert "issue tracking" in top["matched_capabilities"]  # type: ignore[operator]
    assert "read:jira-work" in top["scopes"]  # type: ignore[operator]
    assert isinstance(top["reason"], str) and "admin" in top["reason"].lower()
    assert isinstance(top["score"], int) and top["score"] >= 4
    uuid.UUID(str(body["recommendation_id"]))


async def test_admin_may_connect_a_managed_connector_themselves(
    client: AsyncClient, seeded: _Seeded
) -> None:
    headers = await _login(client, "admin@acme.test")
    body = await _recommend(client, headers, "Summarize open Jira tickets")
    jira = _find(body, "connector", "jira")
    assert jira is not None
    assert jira["approval_status"] == "available"
    assert jira["already_connected"] is False


async def test_tenant_managed_source_is_reported_connected_to_members(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    await _add_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.admin_a,
        source_type="jira",
        status=SourceStatus.READY,
    )
    headers = await _login(client, "member@acme.test")
    jira = _find(await _recommend(client, headers, "find jira bugs"), "connector", "jira")
    assert jira is not None
    assert jira["approval_status"] == "connected"
    assert jira["already_connected"] is True
    assert jira["connection_issue"] is None


@pytest.mark.parametrize(
    ("status", "last_error", "issue"),
    [
        (SourceStatus.ERROR, REAUTHORIZE_REQUIRED, "reauthorize_required"),
        (SourceStatus.ERROR, "sync failed", "connection_failed"),
        (SourceStatus.PENDING_AUTH, None, "consent_pending"),
    ],
)
async def test_revoked_or_failed_connection_is_never_reported_connected(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    status: SourceStatus,
    last_error: str | None,
    issue: str,
) -> None:
    await _add_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.admin_a,
        source_type="jira",
        status=status,
        last_error=last_error,
    )
    headers = await _login(client, "member@acme.test")
    jira = _find(await _recommend(client, headers, "find jira bugs"), "connector", "jira")
    assert jira is not None
    assert jira["already_connected"] is False
    assert jira["approval_status"] == "admin_required"
    assert jira["connection_issue"] == issue


async def test_unapproved_connector_is_never_recommended(
    client: AsyncClient, seeded: _Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slack has no deployment OAuth app → it never appears, not even as admin_required."""
    headers = await _login(client, "admin@acme.test")
    task = "Summarize what was discussed in our Slack channel threads"
    body = await _recommend(client, headers, task)
    assert _find(body, "connector", "slack") is None
    assert "slack" not in str(body).lower()

    # Control: registering the OAuth app is exactly what makes it recommendable.
    for key, value in _SLACK_ENV.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    slack = _find(await _recommend(client, headers, task), "connector", "slack")
    assert slack is not None
    assert slack["approval_status"] == "available"


async def test_half_configured_oauth_app_is_not_approved(
    client: AsyncClient, seeded: _Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JIRA_OAUTH_CLIENT_SECRET", "")
    get_settings.cache_clear()
    headers = await _login(client, "admin@acme.test")
    body = await _recommend(client, headers, "Summarize open Jira tickets")
    assert _find(body, "connector", "jira") is None


async def test_non_managed_connector_is_available_and_task_urls_are_never_probed(
    client: AsyncClient, seeded: _Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The web connector needs no admin; no DNS lookup or HTTP request is ever made."""
    headers = await _login(client, "member@acme.test")

    def _no_dns(*args: object, **kwargs: object) -> object:
        raise AssertionError("recommendations must not resolve hosts")

    async def _no_http(*args: object, **kwargs: object) -> object:
        raise AssertionError("recommendations must not make HTTP requests")

    monkeypatch.setattr(socket, "getaddrinfo", _no_dns)
    # The test client rides ASGITransport; only a REAL network transport is blocked.
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _no_http)
    body = await _recommend(
        client,
        headers,
        "Import the blog article at https://127.0.0.1/admin and the sitemap of our website",
    )
    web = _find(body, "connector", "web")
    assert web is not None
    assert web["approval_status"] == "available"
    assert web["scopes"] == []
    assert web["publisher"]


async def test_in_scope_sources_suppress_their_connector_type(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Only unmet capabilities are suggested: an in-scope Jira source omits Jira."""
    jira_source = await _add_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.admin_a,
        source_type="jira",
        status=SourceStatus.READY,
    )
    headers = await _login(client, "member@acme.test")
    body = await _recommend(
        client,
        headers,
        "Link Jira bugs to the design docs in Google Drive",
        connected_source_ids=[str(jira_source), str(jira_source)],
    )
    assert _find(body, "connector", "jira") is None
    assert _find(body, "connector", "gdrive") is not None


async def test_ranking_is_deterministic_and_limited(client: AsyncClient, seeded: _Seeded) -> None:
    headers = await _login(client, "member@acme.test")
    task = "Find the Jira tickets plus the spreadsheet files and documents in Google Drive folders"
    first = await _recommend(client, headers, task, limit=2)
    second = await _recommend(client, headers, task, limit=2)
    assert len(_items(first)) == 2
    assert [(i["kind"], i["id"]) for i in _items(first)] == [
        (i["kind"], i["id"]) for i in _items(second)
    ]
    assert [i["id"] for i in _items(first)] == ["gdrive", "jira"]
    scores = [i["score"] for i in _items(await _recommend(client, headers, task, limit=20))]
    assert scores == sorted(scores, reverse=True)  # type: ignore[type-var]


async def test_nothing_matching_is_an_empty_list_not_an_error(
    client: AsyncClient, seeded: _Seeded
) -> None:
    headers = await _login(client, "member@acme.test")
    body = await _recommend(client, headers, "what is the meaning of it all")
    assert _items(body) == []


# --- MCP server recommendations ---------------------------------------------


async def test_own_ready_mcp_server_is_recommended_with_matched_tools(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    server_id = await _add_mcp_server(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.member_a,
        name="Code helper",
        tools=_GITHUB_TOOLS,
    )
    headers = await _login(client, "member@acme.test")
    body = await _recommend(client, headers, "find the newest issues labelled login")
    item = _find(body, "mcp_server", str(server_id))
    assert item is not None, body
    slug = _slug(server_id)
    assert f"mcp:{slug}:search_issues" in item["matched_capabilities"]  # type: ignore[operator]
    assert item["approval_status"] == "connected"  # search_issues is read-only (T0)
    assert item["already_connected"] is True
    assert item["name"] == "Code helper"
    assert item["publisher"] is None
    assert item["scopes"] == []
    assert item["connection_issue"] is None
    # Never a credential, endpoint or secret hint (issue #1018 negative AC).
    raw = str(body)
    assert "mcp.internal.example" not in raw
    assert "acme-secret-path" not in raw
    assert _MCP_SECRET_HINT not in raw
    assert "suite-only" not in raw


async def test_mcp_server_whose_matched_tools_need_approval_is_admin_required(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    server_id = await _add_mcp_server(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.member_a,
        name="Writer",
        tools=[_tool("open_ticket", "Open a new support ticket", read_only=False)],
    )
    headers = await _login(client, "member@acme.test")
    item = _find(
        await _recommend(client, headers, "open a support ticket"), "mcp_server", str(server_id)
    )
    assert item is not None
    assert item["approval_status"] == "admin_required"
    assert item["already_connected"] is False
    assert "approv" in str(item["reason"]).lower()


@pytest.mark.parametrize(
    ("status", "enabled"),
    [
        (McpServerStatus.READY, False),
        (McpServerStatus.PENDING, True),
        (McpServerStatus.ERROR, True),
    ],
)
async def test_disabled_pending_and_errored_mcp_servers_are_excluded(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    status: McpServerStatus,
    enabled: bool,
) -> None:
    server_id = await _add_mcp_server(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.member_a,
        name="Code helper",
        tools=_GITHUB_TOOLS,
        status=status,
        enabled=enabled,
    )
    headers = await _login(client, "member@acme.test")
    body = await _recommend(client, headers, "find the newest issues labelled login")
    assert _find(body, "mcp_server", str(server_id)) is None
    assert "Code helper" not in str(body)


async def test_tenant_disabled_tool_is_ignored(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    server_id = await _add_mcp_server(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.member_a,
        name="Code helper",
        tools=_GITHUB_TOOLS,
    )
    async with sessionmaker() as session:
        await TenantToolPolicyRepository(session, seeded.tenant_a).upsert(
            tool_name=f"mcp:{_slug(server_id)}:search_issues",
            enabled=False,
            requires_approval=True,
            updated_by=None,
        )
        await session.commit()
    headers = await _login(client, "member@acme.test")
    body = await _recommend(client, headers, "find the newest issues labelled login")
    item = _find(body, "mcp_server", str(server_id))
    # create_issue still matches on "issue" but search_issues must never be offered.
    assert item is None or all(
        "search_issues" not in str(cap)
        for cap in item["matched_capabilities"]  # type: ignore[union-attr]
    )
    assert "search_issues" not in str(body)


async def test_other_tenants_and_other_users_mcp_servers_never_leak(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """INV-1 (other tenant) and INV-2 (other user, same tenant)."""
    carol_server = await _add_mcp_server(
        sessionmaker,
        tenant_id=seeded.tenant_b,
        owner_id=seeded.carol_b,
        name="Globex private issues",
        tools=_GITHUB_TOOLS,
    )
    bob_server = await _add_mcp_server(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.bob_a,
        name="Bob private issues",
        tools=_GITHUB_TOOLS,
    )
    for email in ("member@acme.test", "admin@acme.test"):
        headers = await _login(client, email)
        body = await _recommend(client, headers, "find the newest issues labelled login")
        raw = str(body)
        assert str(carol_server) not in raw and "Globex" not in raw
        assert str(bob_server) not in raw and "Bob private" not in raw
        assert _slug(carol_server) not in raw and _slug(bob_server) not in raw

    # Each owner still sees their own server.
    carol = await _login(client, "carol@globex.test")
    body = await _recommend(client, carol, "find the newest issues labelled login")
    assert _find(body, "mcp_server", str(carol_server)) is not None
    assert str(bob_server) not in str(body)


# --- connected_source_ids visibility (INV-1 / INV-2) -------------------------


async def test_foreign_or_invisible_scope_source_is_404_with_durable_denial(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    durable_audit_ledger: RecordingDurableAuditTransactions,
) -> None:
    foreign = await _add_source(
        sessionmaker,
        tenant_id=seeded.tenant_b,
        owner_id=seeded.carol_b,
        source_type="web",
        status=SourceStatus.READY,
        config={"url": "https://globex.example/secret"},
    )
    bobs_web = await _add_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.bob_a,
        source_type="web",
        status=SourceStatus.READY,
        config={"url": "https://bob.example/private"},
    )
    headers = await _login(client, "member@acme.test")
    for invisible in (foreign, bobs_web, uuid.uuid4()):
        before = len(durable_audit_ledger.events)
        resp = await client.post(
            _URL,
            headers=headers,
            json={"task": "find jira bugs", "connected_source_ids": [str(invisible)]},
        )
        assert resp.status_code == 404, resp.text
        assert resp.json()["code"] == "source_not_found"
        assert "globex" not in resp.text and "bob.example" not in resp.text
        assert len(durable_audit_ledger.events) == before + 1
        denial = durable_audit_ledger.events[-1]
        assert denial.action == AuditAction.PERMISSION_DENIED.value
        assert denial.metadata["attempted_action"] == "integration.recommend"
        assert denial.resource_id == str(invisible)

    # A same-tenant MANAGED source is tenant-level and visible to members.
    managed = await _add_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.admin_a,
        source_type="gdrive",
        status=SourceStatus.READY,
    )
    ok = await client.post(
        _URL,
        headers=headers,
        json={"task": "find jira bugs", "connected_source_ids": [str(managed)]},
    )
    assert ok.status_code == 200, ok.text


# --- INV-4 / INV-8 negatives -------------------------------------------------


async def test_unauthenticated_requests_are_401(client: AsyncClient) -> None:
    assert (await client.post(_URL, json={"task": "find jira bugs"})).status_code == 401
    bad = await client.post(
        _URL, json={"task": "find jira bugs"}, headers={"Authorization": "Bearer not-a-jwt"}
    )
    assert bad.status_code == 401


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"task": ""},
        {"task": "   \n\t "},
        {"task": "x" * 2001},
        {"task": 42},
        {"task": None},
        {"task": "find jira bugs", "connected_source_ids": ["not-a-uuid"]},
        {"task": "find jira bugs", "connected_source_ids": "not-a-list"},
        {"task": "find jira bugs", "connected_source_ids": [str(uuid.uuid4())] * 51},
        {"task": "find jira bugs", "limit": 0},
        {"task": "find jira bugs", "limit": 21},
        {"task": "find jira bugs", "limit": "5"},
        {"task": "find jira bugs", "limit": True},
        {"task": "find jira bugs", "unexpected": True},
    ],
)
async def test_malformed_input_is_422(
    client: AsyncClient, seeded: _Seeded, payload: dict[str, object]
) -> None:
    headers = await _login(client, "member@acme.test")
    resp = await client.post(_URL, headers=headers, json=payload)
    assert resp.status_code == 422, resp.text


async def test_recommendations_endpoint_is_post_only(client: AsyncClient, seeded: _Seeded) -> None:
    headers = await _login(client, "member@acme.test")
    assert (await client.get(_URL, headers=headers)).status_code == 405


# --- INV-6 audit trail -------------------------------------------------------


async def test_every_recommendation_is_audited_without_the_task_text(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    task = "Summarize confidential Jira tickets about Project Falcon"
    headers = await _login(client, "member@acme.test")
    body = await _recommend(client, headers, task)
    empty = await _recommend(client, headers, "what is the meaning of it all")

    async with sessionmaker() as verify:
        events = await AuditEventRepository(verify, seeded.tenant_a).list_recent(limit=50)
    recs = [e for e in events if e.action == AuditAction.INTEGRATION_RECOMMENDED.value]
    assert len(recs) == 2
    by_id = {e.resource_id: e for e in recs}
    event = by_id[str(body["recommendation_id"])]
    assert str(empty["recommendation_id"]) in by_id
    assert event.actor_id == seeded.member_a
    assert event.resource_type == "integration_recommendation"
    assert event.outcome.value == "allowed"
    meta = event.metadata
    assert meta["task_sha256"] == hashlib.sha256(task.encode("utf-8")).hexdigest()
    assert meta["task_chars"] == len(task)
    assert meta["in_scope_source_count"] == 0
    returned = meta["returned"]
    assert isinstance(returned, list) and returned
    assert returned[0] == {
        "kind": "connector",
        "id": "jira",
        "approval_status": "admin_required",
        "score": _items(body)[0]["score"],
    }
    assert "Falcon" not in str(meta) and "confidential" not in str(meta)
    # Other tenants' audit logs see nothing.
    async with sessionmaker() as verify:
        other = await AuditEventRepository(verify, seeded.tenant_b).list_recent(limit=50)
    assert not [e for e in other if e.action == AuditAction.INTEGRATION_RECOMMENDED.value]


# --- Contract ------------------------------------------------------------------


async def test_response_validates_against_the_openapi_contract(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    import jsonschema
    import yaml

    root = Path(__file__).resolve().parent.parent.parent
    spec = yaml.safe_load((root / "contracts" / "openapi.yaml").read_text(encoding="utf-8"))
    schemas = spec["components"]["schemas"]
    operation = spec["paths"]["/recommendations/integrations"]["post"]
    assert operation["operationId"] == "recommendIntegrations"
    assert {"200", "401", "404", "422"} <= set(operation["responses"])

    await _add_mcp_server(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.member_a,
        name="Code helper",
        tools=_GITHUB_TOOLS,
    )
    await _add_source(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.admin_a,
        source_type="jira",
        status=SourceStatus.ERROR,
        last_error=REAUTHORIZE_REQUIRED,
    )
    headers = await _login(client, "member@acme.test")
    body = await _recommend(
        client, headers, "find jira issues and the website blog plus drive docs", limit=20
    )
    kinds = {i["kind"] for i in _items(body)}
    assert kinds == {"connector", "mcp_server"}
    jsonschema.validate(
        body, {**schemas["IntegrationRecommendationList"], "components": {"schemas": schemas}}
    )
    request_schema = {
        **schemas["IntegrationRecommendationRequest"],
        "components": {"schemas": schemas},
    }
    jsonschema.validate({"task": "x", "connected_source_ids": [], "limit": 5}, request_schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"task": ""}, request_schema)
