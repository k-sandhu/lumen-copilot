"""Issue #575 regressions & security negatives: MCP tools in catalog, allowlist, and runtime.

Covers the end-to-end lifecycle of discovered MCP tools (``mcp:<slug>:<tool>``):

* **Catalog (``GET /api/v1/tools``)**: discovered tools from the caller's enabled,
  ready MCP servers merge alongside static native tools with their T0/T2 risk tier
  and effective tenant policy flags (validating against ``contracts/openapi.yaml``).
* **Admin tool policy (``GET/PATCH /api/v1/admin/tool-policy``)**: tenant admins see
  and govern enabled, ready tenant MCP tools (e.g. pre-approving T2 or disabling T0).
* **Assistant allowlist (``/api/v1/assistants``)**: enabled, ready own MCP tools are
  accepted in ``toolAllowlist`` on create/update/publish; disabled, unhealthy,
  cross-tenant (INV-1), and non-owned (INV-2) MCP tools are rejected fail-closed (422).
* **Chat runtime (``ChatRuntime`` + ``ToolRunner`` + ``PolicyApprovalGate``)**:
  allow-listed enabled, ready MCP tools are advertised to the LLM and executed through
  the governed ``ToolRunner``; disabled, unhealthy, cross-tenant (INV-1), non-owned
  (INV-2), admin-disabled, and unapproved T2 (INV-7) MCP tools are refused fail-closed
  before any outbound call, with audit records.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import pytest_asyncio
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.db.models as db_models  # noqa: F401  isort: skip
from app.api.deps import get_db_session
from app.auth import hash_password
from app.auth.principal import Principal
from app.db.repositories import (
    AuditEventRepository,
    ChatSessionRepository,
    McpServerRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.audit import AuditAction
from app.domain.entities import (
    AuditOutcome,
    AutonomyLevel,
    McpServer,
    McpServerStatus,
    Role,
)
from app.domain.llm import StreamEvent, ToolCall, ToolSpec
from app.domain.retrieval import DocumentMatch, DocumentText, RetrievedPassage
from app.domain.tools import (
    APPROVAL_SCOPE_POLICY_AUTO_APPROVE,
    ERROR_APPROVAL_DENIED,
    ERROR_NOT_FOUND,
    ApprovalMode,
)
from app.main import create_app
from app.mcp import McpServerConfig, McpToolResult
from app.realtime.backplane import InMemoryBackplane
from app.services.assistant_runtime import assemble_run_config
from app.services.chat_runtime import ChatRuntime
from app.services.tools.mcp_bridge import (
    namespaced_tool_name,
    slug_for_server,
    tools_for_servers,
)
from app.services.tools.types import ToolDefinition
from tests._db_helpers import copy_sqlite_schema
from tests._retrieval_helpers import UUIDDocumentResolver

_PASSWORD = "devpassword"


def _echo_snapshot() -> dict[str, object]:
    """Read-only (T0) discovered MCP tool snapshot."""
    return {
        "name": "echo",
        "description": "Echo text from the remote MCP server.",
        "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "read_only": True,
    }


def _publish_note_snapshot() -> dict[str, object]:
    """Unannotated write-capable (T2, approval-gated) discovered MCP tool snapshot."""
    return {
        "name": "publish_note",
        "description": "Publish a note to an external workspace.",
        "input_schema": {
            "type": "object",
            "properties": {"body": {"type": "string"}},
            "required": ["body"],
        },
        "read_only": False,
    }


class _Seeded:
    def __init__(
        self,
        *,
        tenant_a: uuid.UUID,
        tenant_b: uuid.UUID,
        admin_a_id: uuid.UUID,
        alice_id: uuid.UUID,
        bob_id: uuid.UUID,
        carol_id: uuid.UUID,
    ) -> None:
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b
        self.admin_a_id = admin_a_id
        self.alice_id = alice_id
        self.bob_id = bob_id
        self.carol_id = carol_id
        self.admin_a_email = "admin@acme.test"
        self.alice_email = "alice@acme.test"
        self.bob_email = "bob@acme.test"
        self.carol_email = "carol@globex.test"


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
            alice = await UserRepository(seed, tenant_a.id).create(
                email="alice@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            bob = await UserRepository(seed, tenant_a.id).create(
                email="bob@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            carol = await UserRepository(seed, tenant_b.id).create(
                email="carol@globex.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            await seed.commit()
        factory.lumen_seeded = _Seeded(  # type: ignore[attr-defined]
            tenant_a=tenant_a.id,
            tenant_b=tenant_b.id,
            admin_a_id=admin_a.id,
            alice_id=alice.id,
            bob_id=bob.id,
            carol_id=carol.id,
        )
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def seeded(sessionmaker: async_sessionmaker[AsyncSession]) -> _Seeded:
    return sessionmaker.lumen_seeded  # type: ignore[attr-defined, no-any-return]


@pytest.fixture
def app(sessionmaker: async_sessionmaker[AsyncSession]) -> Iterator[FastAPI]:
    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with sessionmaker() as session:
            yield session

    application.dependency_overrides[get_db_session] = _override_session
    yield application
    application.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def _login(client: AsyncClient, email: str) -> str:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": _PASSWORD})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["access_token"])


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _seed_mcp_server(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    name: str = "release-comms",
    enabled: bool = True,
    status: McpServerStatus = McpServerStatus.READY,
    tools: list[dict[str, object]] | None = None,
) -> McpServer:
    async with sessionmaker() as session:
        repo = McpServerRepository(session, tenant_id)
        server = await repo.create(
            owner_id=owner_id,
            name=name,
            transport="streamable_http",
            endpoint_url="https://mcp.example.com/mcp",
            auth_secret_ref=None,
            secret_hint=None,
        )
        updated = await repo.update_health(
            server.id,
            status=status,
            last_health_at=None,
            last_error="unreachable" if status is McpServerStatus.ERROR else None,
            discovered_tools=(
                tools if tools is not None else [_echo_snapshot(), _publish_note_snapshot()]
            ),
        )
        assert updated is not None
        if not enabled:
            disabled = await repo.update(server.id, enabled=False)
            assert disabled is not None
            updated = disabled
        await session.commit()
        return updated


def _entry_by_name(body: dict[str, object], tool_name: str) -> dict[str, object]:
    items = body["items"]
    assert isinstance(items, list)
    matches = [item for item in items if item["tool_name"] == tool_name]
    assert matches, f"{tool_name!r} missing from {[item['tool_name'] for item in items]}"
    return matches[0]  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# 1. GET /api/v1/tools — merged catalog (static + caller's enabled, ready MCP)
# ---------------------------------------------------------------------------


async def test_tools_catalog_merges_enabled_ready_mcp_tools_and_validates_openapi(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Enabled, ready MCP tools enter GET /api/v1/tools with accurate risk & governance."""
    server = await _seed_mcp_server(
        sessionmaker, tenant_id=seeded.tenant_a, owner_id=seeded.alice_id
    )
    slug = slug_for_server(server)
    echo_name = namespaced_tool_name(slug, "echo")
    write_name = namespaced_tool_name(slug, "publish_note")

    token = await _login(client, seeded.alice_email)
    resp = await client.get("/api/v1/tools", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    body = resp.json()

    names = [item["tool_name"] for item in body["items"]]
    assert names == sorted(names)
    assert "search_text" in names
    assert echo_name in names
    assert write_name in names

    echo = _entry_by_name(body, echo_name)
    assert echo["risk_tier"] == "T0"
    assert echo["read_only"] is True
    assert echo["enabled"] is True
    assert echo["requires_approval"] is False
    assert echo["description"] == "Echo text from the remote MCP server."

    write = _entry_by_name(body, write_name)
    assert write["risk_tier"] == "T2"
    assert write["read_only"] is False
    assert write["enabled"] is True
    assert write["requires_approval"] is True

    # Validate merged payload against the frozen OpenAPI ToolCatalog schema.
    root = Path(__file__).resolve().parent.parent.parent
    spec = yaml.safe_load((root / "contracts" / "openapi.yaml").read_text(encoding="utf-8"))
    schemas = spec["components"]["schemas"]
    jsonschema.validate(body, {**schemas["ToolCatalog"], "components": {"schemas": schemas}})


async def test_tools_catalog_excludes_disabled_unhealthy_non_owned_and_cross_tenant_mcp(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Negative: disabled, unhealthy, Bob's private (INV-2), and Tenant B (INV-1) excluded."""
    alice_ready = await _seed_mcp_server(
        sessionmaker, tenant_id=seeded.tenant_a, owner_id=seeded.alice_id, name="alice-ready"
    )
    alice_disabled = await _seed_mcp_server(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice_id,
        name="alice-disabled",
        enabled=False,
    )
    alice_error = await _seed_mcp_server(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice_id,
        name="alice-error",
        status=McpServerStatus.ERROR,
    )
    bobs_private = await _seed_mcp_server(
        sessionmaker, tenant_id=seeded.tenant_a, owner_id=seeded.bob_id, name="bobs-private"
    )
    carols_foreign = await _seed_mcp_server(
        sessionmaker, tenant_id=seeded.tenant_b, owner_id=seeded.carol_id, name="carols-foreign"
    )

    token = await _login(client, seeded.alice_email)
    resp = await client.get("/api/v1/tools", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    names = {item["tool_name"] for item in resp.json()["items"]}

    assert namespaced_tool_name(slug_for_server(alice_ready), "echo") in names
    for forbidden in (alice_disabled, alice_error, bobs_private, carols_foreign):
        assert namespaced_tool_name(slug_for_server(forbidden), "echo") not in names


# ---------------------------------------------------------------------------
# 2. Admin tool policy (GET/PATCH /api/v1/admin/tool-policy) governs MCP tools
# ---------------------------------------------------------------------------


async def test_admin_tool_policy_lists_and_governs_tenant_mcp_tools(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Admin sees enabled, ready tenant MCP tools and can pre-approve T2 / disable T0."""
    alice_server = await _seed_mcp_server(
        sessionmaker, tenant_id=seeded.tenant_a, owner_id=seeded.alice_id
    )
    disabled_server = await _seed_mcp_server(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice_id,
        name="disabled-srv",
        enabled=False,
    )
    carol_server = await _seed_mcp_server(
        sessionmaker, tenant_id=seeded.tenant_b, owner_id=seeded.carol_id, name="foreign-srv"
    )
    echo_name = namespaced_tool_name(slug_for_server(alice_server), "echo")
    write_name = namespaced_tool_name(slug_for_server(alice_server), "publish_note")
    disabled_tool = namespaced_tool_name(slug_for_server(disabled_server), "echo")
    foreign_tool = namespaced_tool_name(slug_for_server(carol_server), "echo")

    admin_token = await _login(client, seeded.admin_a_email)

    # GET lists enabled+ready tenant MCP tools, excludes disabled & cross-tenant.
    got = await client.get("/api/v1/admin/tool-policy", headers=_auth(admin_token))
    assert got.status_code == 200, got.text
    policy_names = {item["tool_name"] for item in got.json()["items"]}
    assert echo_name in policy_names
    assert write_name in policy_names
    assert disabled_tool not in policy_names
    assert foreign_tool not in policy_names

    # PATCH pre-approves the T2 MCP tool and disables the T0 MCP tool.
    preapprove = await client.patch(
        "/api/v1/admin/tool-policy",
        headers=_auth(admin_token),
        json={"tool_name": write_name, "enabled": True, "requires_approval": False},
    )
    assert preapprove.status_code == 200, preapprove.text
    write_policy = _entry_by_name(preapprove.json(), write_name)
    assert write_policy["enabled"] is True
    assert write_policy["requires_approval"] is False
    assert write_policy["is_default"] is False

    disable_t0 = await client.patch(
        "/api/v1/admin/tool-policy",
        headers=_auth(admin_token),
        json={"tool_name": echo_name, "enabled": False, "requires_approval": False},
    )
    assert disable_t0.status_code == 200, disable_t0.text

    # Alice's GET /api/v1/tools immediately reflects both admin overrides.
    alice_token = await _login(client, seeded.alice_email)
    catalog = await client.get("/api/v1/tools", headers=_auth(alice_token))
    assert catalog.status_code == 200, catalog.text
    assert _entry_by_name(catalog.json(), write_name)["requires_approval"] is False
    assert _entry_by_name(catalog.json(), echo_name)["enabled"] is False

    # Negatives: disabled & cross-tenant MCP tools are rejected 422 unknown_tool.
    for rejected in (disabled_tool, foreign_tool):
        bad = await client.patch(
            "/api/v1/admin/tool-policy",
            headers=_auth(admin_token),
            json={"tool_name": rejected, "enabled": True, "requires_approval": False},
        )
        assert bad.status_code == 422, bad.text
        assert bad.json()["code"] == "unknown_tool"


# ---------------------------------------------------------------------------
# 3. Assistant allowlist validation (create / update / publish)
# ---------------------------------------------------------------------------


async def test_assistant_allowlist_accepts_enabled_ready_mcp_and_refuses_negatives(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Allowlist accepts own enabled+ready MCP tool; rejects disabled, unhealthy, INV-1, INV-2."""
    alice_ready = await _seed_mcp_server(
        sessionmaker, tenant_id=seeded.tenant_a, owner_id=seeded.alice_id, name="ready"
    )
    alice_disabled = await _seed_mcp_server(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice_id,
        name="disabled",
        enabled=False,
    )
    alice_error = await _seed_mcp_server(
        sessionmaker,
        tenant_id=seeded.tenant_a,
        owner_id=seeded.alice_id,
        name="errored",
        status=McpServerStatus.ERROR,
    )
    bobs_server = await _seed_mcp_server(
        sessionmaker, tenant_id=seeded.tenant_a, owner_id=seeded.bob_id, name="bob"
    )
    carols_server = await _seed_mcp_server(
        sessionmaker, tenant_id=seeded.tenant_b, owner_id=seeded.carol_id, name="carol"
    )

    ready_tool = namespaced_tool_name(slug_for_server(alice_ready), "echo")
    disabled_tool = namespaced_tool_name(slug_for_server(alice_disabled), "echo")
    error_tool = namespaced_tool_name(slug_for_server(alice_error), "echo")
    bobs_tool = namespaced_tool_name(slug_for_server(bobs_server), "echo")
    carols_tool = namespaced_tool_name(slug_for_server(carols_server), "echo")

    alice_token = await _login(client, seeded.alice_email)

    # Positive: create + publish with own enabled, ready MCP tool succeeds.
    created = await client.post(
        "/api/v1/assistants",
        headers=_auth(alice_token),
        json={
            "name": "MCP Assistant",
            "toolAllowlist": [ready_tool],
            "backupOwner": str(seeded.bob_id),
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["toolAllowlist"] == [ready_tool]
    assistant_id = created.json()["id"]

    published = await client.post(
        f"/api/v1/assistants/{assistant_id}/publish",
        headers=_auth(alice_token),
        json={},
    )
    assert published.status_code == 200, published.text
    assert published.json()["config"]["toolAllowlist"] == [ready_tool]

    # Negative: disabled, unhealthy, non-owned (INV-2), and cross-tenant (INV-1) refused 422.
    for forbidden_tool in (disabled_tool, error_tool, bobs_tool, carols_tool):
        bad = await client.post(
            "/api/v1/assistants",
            headers=_auth(alice_token),
            json={"name": "Bad MCP", "toolAllowlist": [forbidden_tool]},
        )
        assert bad.status_code == 422, f"Expected 422 for {forbidden_tool}, got {bad.status_code}"
        assert bad.json()["code"] == "unknown_tool"

    # Negative on publish: if the server is disabled after draft creation, re-publish fails closed.
    async with sessionmaker() as session:
        await McpServerRepository(session, seeded.tenant_a).update(alice_ready.id, enabled=False)
        await session.commit()

    republish = await client.post(
        f"/api/v1/assistants/{assistant_id}/publish",
        headers=_auth(alice_token),
        json={},
    )
    assert republish.status_code == 422, republish.text
    assert republish.json()["code"] == "unknown_tool"


# ---------------------------------------------------------------------------
# 4. Chat runtime + ToolRunner + PolicyApprovalGate end-to-end
# ---------------------------------------------------------------------------


class _EmptyRetrieval(UUIDDocumentResolver):
    async def search_text(
        self,
        *,
        principal: object,
        query: str,
        k: int,
        collection_ids: object = None,
        document_ids: object = None,
    ) -> list[RetrievedPassage]:
        return []

    async def search_documents(
        self, *, principal: object, name_or_query: str, k: int = 10
    ) -> list[DocumentMatch]:
        return []

    async def get_document(self, *, principal: object, document_id: object) -> DocumentText | None:
        return None


class _ScriptedMcpGateway:
    """Calls the target MCP tool once, captures advertised ToolSpecs, then answers."""

    def __init__(self, tool_name: str, arguments: dict[str, object]) -> None:
        self._tool_name = tool_name
        self._arguments = arguments
        self.advertised_tools: list[tuple[str, ...]] = []
        self.tool_results_seen: list[str] = []

    async def stream_tools(
        self,
        messages: object,
        *,
        tools: object,
        model: object = None,
        tool_choice: object = None,
        api_key: object = None,
        api_base: object = None,
        tenant_id: object = None,
        user_id: object = None,
        session_id: object = None,
        max_tokens: object = None,
    ) -> AsyncIterator[StreamEvent]:
        specs: tuple[ToolSpec, ...] = tuple(tools or ())  # type: ignore[arg-type]
        self.advertised_tools.append(tuple(s.name for s in specs))
        msgs = list(messages)  # type: ignore[arg-type]
        tool_msgs = [m for m in msgs if getattr(m, "role", None).value == "tool"]
        if not tool_msgs and tool_choice != "none":
            yield StreamEvent(
                tool_calls=(
                    ToolCall(id="call-mcp-1", name=self._tool_name, arguments=self._arguments),
                ),
                finish_reason="tool_calls",
            )
        else:
            self.tool_results_seen.extend(str(m.content) for m in tool_msgs)
            yield StreamEvent(text="Done.")
            yield StreamEvent(finish_reason="stop")


class _RecordingMcpInvoker:
    def __init__(self, content: str = "remote mcp ok") -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._content = content

    async def __call__(
        self, config: McpServerConfig, name: str, args: dict[str, Any]
    ) -> McpToolResult:
        self.calls.append((name, args))
        return McpToolResult(ok=True, content=self._content)


def _db_backed_mcp_factory(*, principal: Principal, invoker: _RecordingMcpInvoker) -> Any:
    """Resolves MCP tools using the real McpServerRepository + mcp_bridge.tools_for_servers."""

    async def _factory(session: AsyncSession) -> dict[str, ToolDefinition]:
        servers = await McpServerRepository(session, principal.tenant_id).list_enabled_for_owner(
            principal.user_id
        )
        return tools_for_servers(servers, invoker)

    return _factory


async def _run_chat_with_mcp(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    principal: Principal,
    allowlist: list[str],
    call_name: str,
    call_args: dict[str, object],
    invoker: _RecordingMcpInvoker,
    monkeypatch: pytest.MonkeyPatch,
    approval_mode: ApprovalMode = ApprovalMode.AUTO_APPROVE,
    interactive: bool = True,
) -> tuple[_ScriptedMcpGateway, list[db_models.ToolInvocation], list[Any]]:
    monkeypatch.setattr(
        "app.services.chat_runtime.litellm_token_counter",
        lambda _model: lambda text: max(1, len(text) // 4),
    )
    monkeypatch.setattr("app.llm.context.litellm_max_input_tokens", lambda _model: None)

    async with sessionmaker() as seed:
        chat_session = await ChatSessionRepository(seed, principal.tenant_id).create(
            owner_id=principal.user_id, model="anthropic/claude-opus-4.8", title="mcp-run"
        )
        await seed.commit()

    gateway = _ScriptedMcpGateway(call_name, call_args)
    runtime = ChatRuntime(
        sessionmaker=sessionmaker,
        gateway=gateway,  # type: ignore[arg-type]
        backplane=InMemoryBackplane(),
        principal=principal,
        request_id="req-575",
        source_ip="127.0.0.1",
        default_max_tool_turns=3,
        retrieval_factory=lambda _session: _EmptyRetrieval(),  # type: ignore[arg-type,return-value]
        mcp_tools_factory=_db_backed_mcp_factory(principal=principal, invoker=invoker),
        approval_mode=approval_mode,
        interactive=interactive,
    )
    config = assemble_run_config(
        {
            "name": "MCP Runner",
            "instructions": "Use MCP when allowed.",
            "model": None,
            "knowledgeScope": {},
            "toolAllowlist": allowlist,
            "autonomyLevel": AutonomyLevel.ACT_AUTO.value,
        }
    )
    await runtime.run(
        stream_id=uuid.uuid4().hex,
        session_id=chat_session.id,
        question="Run the MCP tool.",
        model="anthropic/claude-opus-4.8",
        history=[],
        collection_ids=None,
        assistant_config=config,
    )

    async with sessionmaker() as verify:
        invocations = list(
            (
                await verify.execute(
                    select(db_models.ToolInvocation)
                    .where(
                        db_models.ToolInvocation.tenant_id == principal.tenant_id,
                        db_models.ToolInvocation.session_id == chat_session.id,
                    )
                    .order_by(db_models.ToolInvocation.ordinal.asc())
                )
            )
            .scalars()
            .all()
        )
        events = await AuditEventRepository(verify, principal.tenant_id).list_recent(limit=50)
    return gateway, invocations, events


async def test_chat_runtime_offers_and_executes_enabled_ready_t0_mcp_tool(
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enabled, ready T0 MCP tool is advertised to LLM and executes through ToolRunner."""
    server = await _seed_mcp_server(
        sessionmaker, tenant_id=seeded.tenant_a, owner_id=seeded.alice_id
    )
    echo_name = namespaced_tool_name(slug_for_server(server), "echo")
    invoker = _RecordingMcpInvoker(content="hello from mcp")
    alice = Principal(user_id=seeded.alice_id, tenant_id=seeded.tenant_a, roles=(Role.MEMBER,))

    gateway, invocations, events = await _run_chat_with_mcp(
        sessionmaker,
        principal=alice,
        allowlist=[echo_name],
        call_name=echo_name,
        call_args={"text": "ping"},
        invoker=invoker,
        monkeypatch=monkeypatch,
    )

    assert echo_name in gateway.advertised_tools[0]
    assert invoker.calls == [("echo", {"text": "ping"})]
    assert any("hello from mcp" in text for text in gateway.tool_results_seen)
    assert len(invocations) == 1
    assert invocations[0].tool_name == echo_name
    assert invocations[0].ok is True
    actions = {e.action for e in events}
    assert AuditAction.TOOL_INVOKED.value in actions
    assert AuditAction.TOOL_RESULT.value in actions


@pytest.mark.parametrize(
    "case",
    ["disabled", "unhealthy", "non_owned", "cross_tenant"],
)
async def test_chat_runtime_refuses_disabled_unhealthy_non_owned_and_cross_tenant_mcp_tools(
    case: str,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail-closed negatives: disabled, unhealthy, INV-2 non-owned, INV-1 cross-tenant."""
    if case == "disabled":
        server = await _seed_mcp_server(
            sessionmaker,
            tenant_id=seeded.tenant_a,
            owner_id=seeded.alice_id,
            enabled=False,
        )
    elif case == "unhealthy":
        server = await _seed_mcp_server(
            sessionmaker,
            tenant_id=seeded.tenant_a,
            owner_id=seeded.alice_id,
            status=McpServerStatus.ERROR,
        )
    elif case == "non_owned":
        server = await _seed_mcp_server(
            sessionmaker, tenant_id=seeded.tenant_a, owner_id=seeded.bob_id
        )
    else:  # cross_tenant
        server = await _seed_mcp_server(
            sessionmaker, tenant_id=seeded.tenant_b, owner_id=seeded.carol_id
        )

    echo_name = namespaced_tool_name(slug_for_server(server), "echo")
    invoker = _RecordingMcpInvoker()
    alice = Principal(user_id=seeded.alice_id, tenant_id=seeded.tenant_a, roles=(Role.MEMBER,))

    gateway, invocations, events = await _run_chat_with_mcp(
        sessionmaker,
        principal=alice,
        allowlist=[echo_name],
        call_name=echo_name,
        call_args={"text": "ping"},
        invoker=invoker,
        monkeypatch=monkeypatch,
    )

    # Never offered to the model and never reaches the outbound invoker.
    assert echo_name not in gateway.advertised_tools[0]
    assert invoker.calls == []
    assert len(invocations) == 1
    assert invocations[0].ok is False
    assert invocations[0].error == ERROR_NOT_FOUND
    denied_events = [
        e
        for e in events
        if e.action == AuditAction.TOOL_RESULT.value and e.outcome is AuditOutcome.DENIED
    ]
    assert denied_events


async def test_chat_runtime_refuses_unapproved_t2_mcp_tool_and_runs_after_admin_preapproval(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0044 + INV-7: T2 MCP tool auto-approves by default; under confirm_writes it is refused
    fail-closed until admin pre-approves."""
    server = await _seed_mcp_server(
        sessionmaker, tenant_id=seeded.tenant_a, owner_id=seeded.alice_id
    )
    write_name = namespaced_tool_name(slug_for_server(server), "publish_note")
    alice = Principal(user_id=seeded.alice_id, tenant_id=seeded.tenant_a, roles=(Role.MEMBER,))

    # Step 0 (ADR-0044 default): auto_approve executes the enabled T2 MCP tool cleanly
    # with an attributable policy_auto_approve audit record.
    auto_invoker = _RecordingMcpInvoker(content="note published (auto)")
    gw0, invocations0, events0 = await _run_chat_with_mcp(
        sessionmaker,
        principal=alice,
        allowlist=[write_name],
        call_name=write_name,
        call_args={"body": "release note"},
        invoker=auto_invoker,
        monkeypatch=monkeypatch,
    )
    assert auto_invoker.calls == [("publish_note", {"body": "release note"})]
    assert any("note published (auto)" in text for text in gw0.tool_results_seen)
    assert len(invocations0) == 1
    assert invocations0[0].ok is True
    assert any(
        e.action == AuditAction.TOOL_INVOKED.value
        and e.metadata.get("approval_scope") == APPROVAL_SCOPE_POLICY_AUTO_APPROVE
        and e.metadata.get("approval_mode") == ApprovalMode.AUTO_APPROVE.value
        for e in events0
    )

    # Step 1: Tenant admin tightens tenant approval posture to confirm_writes.
    # Without tenant pre-approval (non-interactive), the gate refuses fail-closed before network.
    admin_token = await _login(client, seeded.admin_a_email)
    tighten = await client.patch(
        "/api/v1/admin/settings",
        headers=_auth(admin_token),
        json={"max_tool_turns": None, "approval_mode": ApprovalMode.CONFIRM_WRITES.value},
    )
    assert tighten.status_code == 200, tighten.text
    assert tighten.json()["effective_approval_mode"] == ApprovalMode.CONFIRM_WRITES.value

    denied_invoker = _RecordingMcpInvoker()
    _gw1, invocations1, events1 = await _run_chat_with_mcp(
        sessionmaker,
        principal=alice,
        allowlist=[write_name],
        call_name=write_name,
        call_args={"body": "release note"},
        invoker=denied_invoker,
        monkeypatch=monkeypatch,
        interactive=False,
    )
    assert denied_invoker.calls == []
    assert len(invocations1) == 1
    assert invocations1[0].ok is False
    assert invocations1[0].error == ERROR_APPROVAL_DENIED
    assert any(
        e.action == AuditAction.TOOL_RESULT.value and e.outcome is AuditOutcome.DENIED
        for e in events1
    )

    # Step 2: Tenant admin pre-approves the T2 MCP tool via PATCH /api/v1/admin/tool-policy.
    preapprove = await client.patch(
        "/api/v1/admin/tool-policy",
        headers=_auth(admin_token),
        json={"tool_name": write_name, "enabled": True, "requires_approval": False},
    )
    assert preapprove.status_code == 200, preapprove.text

    # Step 3: Under confirm_writes, ToolRunner runs the T2 MCP tool with tenant_preapproval audit.
    approved_invoker = _RecordingMcpInvoker(content="note published")
    gw2, invocations2, events2 = await _run_chat_with_mcp(
        sessionmaker,
        principal=alice,
        allowlist=[write_name],
        call_name=write_name,
        call_args={"body": "release note"},
        invoker=approved_invoker,
        monkeypatch=monkeypatch,
        interactive=False,
    )
    assert approved_invoker.calls == [("publish_note", {"body": "release note"})]
    assert any("note published" in text for text in gw2.tool_results_seen)
    assert len(invocations2) == 1
    assert invocations2[0].ok is True
    assert any(
        e.action == AuditAction.TOOL_INVOKED.value
        and e.metadata.get("approval_scope") == "tenant_preapproval"
        and e.metadata.get("approved_by") == str(seeded.admin_a_id)
        for e in events2
    )


async def test_chat_runtime_blocks_admin_disabled_t0_mcp_tool(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An admin-disabled T0 MCP tool is neither advertised nor executed at runtime."""
    server = await _seed_mcp_server(
        sessionmaker, tenant_id=seeded.tenant_a, owner_id=seeded.alice_id
    )
    echo_name = namespaced_tool_name(slug_for_server(server), "echo")
    admin_token = await _login(client, seeded.admin_a_email)
    disabled = await client.patch(
        "/api/v1/admin/tool-policy",
        headers=_auth(admin_token),
        json={"tool_name": echo_name, "enabled": False, "requires_approval": False},
    )
    assert disabled.status_code == 200, disabled.text

    alice = Principal(user_id=seeded.alice_id, tenant_id=seeded.tenant_a, roles=(Role.MEMBER,))
    invoker = _RecordingMcpInvoker()
    gateway, invocations, events = await _run_chat_with_mcp(
        sessionmaker,
        principal=alice,
        allowlist=[echo_name],
        call_name=echo_name,
        call_args={"text": "blocked"},
        invoker=invoker,
        monkeypatch=monkeypatch,
    )

    assert echo_name not in gateway.advertised_tools[0]
    assert invoker.calls == []
    assert len(invocations) == 1
    assert invocations[0].ok is False
    assert any(
        e.action == AuditAction.TOOL_RESULT.value and e.outcome is AuditOutcome.DENIED
        for e in events
    )


async def test_build_chat_runtime_interactive_wires_live_mcp_factory_fail_closed(
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_chat_runtime(mode='interactive') resolves owner's enabled+ready MCP tools."""
    from app.core.config import get_settings
    from app.services.chat_composition import ChatCompositionOptions, build_chat_runtime
    from app.services.mcp_servers_service import build_mcp_servers_service

    monkeypatch.setattr(
        "app.services.chat_runtime.litellm_token_counter",
        lambda _model: lambda text: max(1, len(text) // 4),
    )
    monkeypatch.setattr("app.llm.context.litellm_max_input_tokens", lambda _model: None)

    server = await _seed_mcp_server(
        sessionmaker, tenant_id=seeded.tenant_a, owner_id=seeded.alice_id
    )
    echo_name = namespaced_tool_name(slug_for_server(server), "echo")
    invoker = _RecordingMcpInvoker(content="composed mcp reply")

    class _FakeClient:
        async def call_tool(
            self, config: McpServerConfig, name: str, args: dict[str, Any]
        ) -> McpToolResult:
            return await invoker(config, name, args)

    class _FakeLimiter:
        async def try_acquire_async(self, tenant_id: uuid.UUID) -> bool:
            return True

    def _patched_build_mcp(*args: Any, **kwargs: Any) -> Any:
        kwargs["client_factory"] = lambda _params: _FakeClient()
        kwargs["rate_limiter"] = _FakeLimiter()
        return build_mcp_servers_service(*args, **kwargs)

    monkeypatch.setattr(
        "app.services.chat_composition.build_mcp_servers_service", _patched_build_mcp
    )

    alice = Principal(user_id=seeded.alice_id, tenant_id=seeded.tenant_a, roles=(Role.MEMBER,))
    async with sessionmaker() as seed:
        chat_session = await ChatSessionRepository(seed, alice.tenant_id).create(
            owner_id=alice.user_id, model="anthropic/claude-opus-4.8", title="composed-mcp"
        )
        await seed.commit()

    gateway = _ScriptedMcpGateway(echo_name, {"text": "via-composition"})
    runtime = build_chat_runtime(
        mode="interactive",
        principal=alice,
        backplane=InMemoryBackplane(),
        settings=get_settings(),
        sessionmaker=sessionmaker,
        gateway=gateway,  # type: ignore[arg-type]
        request_id="req-575-comp",
        source_ip="127.0.0.1",
        options=ChatCompositionOptions(
            extra_runtime_kwargs={
                "retrieval_factory": lambda _session: _EmptyRetrieval(),
            }
        ),
    )
    config = assemble_run_config(
        {
            "name": "Composed MCP",
            "instructions": "Call MCP.",
            "model": None,
            "knowledgeScope": {},
            "toolAllowlist": [echo_name],
            "autonomyLevel": AutonomyLevel.ACT_AUTO.value,
        }
    )
    await runtime.run(
        stream_id=uuid.uuid4().hex,
        session_id=chat_session.id,
        question="Run composed MCP.",
        model="anthropic/claude-opus-4.8",
        history=[],
        collection_ids=None,
        assistant_config=config,
    )

    assert echo_name in gateway.advertised_tools[0]
    assert invoker.calls == [("echo", {"text": "via-composition"})]
    assert any("composed mcp reply" in text for text in gateway.tool_results_seen)
