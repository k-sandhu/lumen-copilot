"""Regression + negative tests for provider evidence invalidation on vault mutations (#820).

Internal ``SecretsService`` mutations (``store_secret`` upsert, ``rotate_secret_value``,
``delete_secret``) must atomically invalidate validation evidence (including migration
grandfathering) on every referencing ``llm_providers`` row within the same tenant
(INV-1), audit the invalidation with presence-only metadata (INV-6, spec 0029), retain
presence-only hints (never key-derived fragments), serialize against concurrent probes
via the tenant-scoped ``FOR UPDATE`` row lock, and leave the provider unroutable until
re-discovered and re-tested.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.db.models  # noqa: F401  isort: skip
from app.auth.principal import Principal
from app.core.crypto import SecretsCipher, generate_master_key
from app.core.errors import NotFoundError, ValidationError
from app.db import models
from app.db.repositories import (
    AuditEventRepository,
    LlmProviderRepository,
    SecretRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.audit import AuditAction
from app.domain.entities import LlmProvider, LlmProviderStatus, Role, SecretKind
from app.services import llm_providers_service as provider_svc
from app.services.audit import AuditSink, PermissionDeniedContext
from app.services.provider_models import (
    is_routable,
    list_provider_models,
    make_provider_model_id,
    resolve_provider_model,
)
from app.services.secrets_service import SecretsService
from tests._db_helpers import copy_sqlite_schema
from tests.test_provider_models import _provider

_CIPHER = SecretsCipher(generate_master_key())
_INITIAL_KEY = "sk-initial-provider-secret-Aa11"
_ROTATED_KEY = "sk-rotated-provider-secret-Zz99"
_BASE_URL = "https://provider.example.com/v1"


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
        yield async_sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def session(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with sessionmaker() as sess:
        yield sess


@pytest_asyncio.fixture
async def two_tenants(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    tenants = TenantRepository(session)
    a = await tenants.create(name="Tenant A")
    b = await tenants.create(name="Tenant B")
    return a.id, b.id


async def _make_user(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    email: str,
    *,
    roles: list[Role] | None = None,
) -> uuid.UUID:
    user = await UserRepository(session, tenant_id).create(
        email=email,
        password_hash="h",
        roles=roles or [Role.ADMIN],
    )
    return user.id


def _secrets_service(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    roles: tuple[Role, ...] = (Role.ADMIN,),
    audit: AuditSink | None = None,
    request_id: str = "req-vault-820",
) -> SecretsService:
    sink = audit if audit is not None else AuditSink(AuditEventRepository(session, tenant_id))
    return SecretsService(
        session,
        tenant_id=tenant_id,
        owner_id=owner_id,
        roles=roles,
        cipher=_CIPHER,
        audit=sink,
        request_id=request_id,
        source_ip="203.0.113.10",
    )


def _provider_service(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    discovery_client: httpx.AsyncClient,
    secrets: SecretsService | None = None,
) -> provider_svc.LlmProviderService:
    audit = AuditSink(AuditEventRepository(session, tenant_id))
    denials = PermissionDeniedContext(
        SimpleNamespace(tenant_id=tenant_id, emit=AsyncMock()),  # type: ignore[arg-type]
        principal=Principal(owner_id, tenant_id, (Role.ADMIN,)),
        request_id="req-provider-820",
        source_ip="203.0.113.10",
    )
    vault = secrets or _secrets_service(
        session, tenant_id=tenant_id, owner_id=owner_id, audit=audit
    )
    return provider_svc.LlmProviderService(
        session,
        tenant_id=tenant_id,
        owner_id=owner_id,
        roles=(Role.ADMIN,),
        secrets=vault,
        audit=audit,
        denials=denials,
        request_id="req-provider-820",
        source_ip="203.0.113.10",
        user_agent="lumen-test/1.0",
        discovery_client=discovery_client,
    )


async def _seed_ready_provider(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    api_key: str = _INITIAL_KEY,
    grandfathered: bool = False,
) -> tuple[LlmProvider, uuid.UUID, str]:
    """Create a provider + bound vault secret and mark it READY with evidence."""
    providers = LlmProviderRepository(session, tenant_id)
    vault = _secrets_service(session, tenant_id=tenant_id, owner_id=owner_id)
    created = await providers.create(
        owner_id=owner_id,
        name="Acme OpenAI",
        provider_type="openai_compatible",
        base_url=_BASE_URL,
        api_key_secret_ref=None,
        secret_hint=None,
    )
    secret_name = f"llm-provider-key:{created.id}"
    ref = await vault.store_secret(
        name=secret_name,
        kind=SecretKind.OTHER,
        plaintext=api_key,
        include_hint=False,
    )
    await providers.update(created.id, api_key_secret_ref=ref.id, secret_hint=ref.hint)

    now = datetime.now(UTC)
    checks = (
        [
            {"name": "config_valid", "status": "passed", "code": None},
            {"name": "reachable", "status": "passed", "code": None},
            {"name": "catalog_discovered", "status": "passed", "code": None},
            {"name": "auth_verified", "status": "unverified", "code": None},
            {"name": "capabilities_verified", "status": "unverified", "code": None},
        ]
        if grandfathered
        else provider_svc._test_checks(has_key=True, error=None)
    )
    result_record: dict[str, object] | None = (
        None
        if grandfathered
        else {
            "status": "ready",
            "checks": checks,
            "stage": None,
            "code": None,
            "retryable": False,
            "correlation_id": "req-seed",
            "tested_model": "openai/gpt-4o",
            "validated_at": now.isoformat(),
        }
    )
    ready = await providers.set_discovery(
        created.id,
        status=LlmProviderStatus.READY,
        discovered_models=[{"id": "openai/gpt-4o", "label": "GPT-4o"}],
        last_error=None,
        last_discovery_at=now,
        validation_checks=checks,
        last_error_code=None,
        validated_at=now,
        validation_result=result_record,
    )
    assert ready is not None
    if grandfathered:
        await session.execute(
            update(models.LlmProvider)
            .where(models.LlmProvider.id == ready.id)
            .values(validation_grandfathered=True)
        )
        await session.flush()
        ready = await providers.get(ready.id)
        assert ready is not None
        assert ready.validation_grandfathered is True
    return ready, ref.id, secret_name


def _assert_invalidated(provider: LlmProvider, *, expect_has_key: bool) -> None:
    assert provider.status is LlmProviderStatus.PENDING
    assert provider.validation_checks == []
    assert provider.validation_result is None
    assert provider.validated_at is None
    assert provider.validation_grandfathered is False
    assert provider.last_error is None
    assert provider.last_error_code is None
    assert provider.discovered_models == []
    assert provider.last_discovery_at is None
    assert is_routable(provider) is False
    if expect_has_key:
        assert provider.api_key_secret_ref is not None
        assert provider.secret_hint == "****"
    else:
        assert provider.api_key_secret_ref is None
        assert provider.secret_hint is None


# ---------------------------------------------------------------------------
# AC 1-3: internal vault mutations invalidate readiness, block routing/picker,
# preserve presence-only hints/audits, and require revalidation.
# ---------------------------------------------------------------------------


async def test_rotate_secret_value_invalidates_provider_evidence_and_requires_revalidation(
    session: AsyncSession,
    two_tenants: tuple[uuid.UUID, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_a, _ = two_tenants
    admin_a = await _make_user(session, tenant_a, "admin@a.test")
    ready, secret_id, _ = await _seed_ready_provider(session, tenant_id=tenant_a, owner_id=admin_a)
    providers = LlmProviderRepository(session, tenant_a)
    model_id = make_provider_model_id(ready.id, "openai/gpt-4o")

    # Pre-condition: routable and present in the picker.
    assert len(await list_provider_models(providers)) == 1
    assert await resolve_provider_model(model_id, providers) is not None

    vault = _secrets_service(session, tenant_id=tenant_a, owner_id=admin_a)
    rotated_ref = await vault.rotate_secret_value(secret_id, plaintext=_ROTATED_KEY)

    # AC 3: presence-only hint — never reveals the tail of the rotated key.
    assert rotated_ref.hint == "****"
    stored_secret = await SecretRepository(session, tenant_a).get(secret_id)
    assert stored_secret is not None
    assert stored_secret.hint == "****"

    # AC 1 & AC 2: provider evidence invalidated; leaves picker and refuses routing.
    after = await providers.get(ready.id)
    assert after is not None
    _assert_invalidated(after, expect_has_key=True)
    assert await list_provider_models(providers) == []
    assert await resolve_provider_model(model_id, providers) is None

    # INV-6 + AC 3: audited with presence-only metadata (no key material/tail).
    events = await AuditEventRepository(session, tenant_a).list_recent(limit=20)
    secret_rotations = [
        e
        for e in events
        if e.action == AuditAction.SECRET_CREATED.value and e.metadata.get("rotation") == "in_place"
    ]
    assert len(secret_rotations) == 1
    assert secret_rotations[0].metadata.get("has_secret") is True
    assert "hint" not in secret_rotations[0].metadata

    provider_updates = [
        e
        for e in events
        if e.action == AuditAction.LLM_PROVIDER_UPDATED.value and e.resource_id == str(ready.id)
    ]
    assert len(provider_updates) == 1
    assert provider_updates[0].metadata.get("has_api_key") is True
    assert provider_updates[0].metadata.get("validation_invalidated") is True
    assert provider_updates[0].metadata.get("reason") == "vault_secret_rotated"

    audit_blob = repr([(e.action, e.metadata) for e in events])
    assert _ROTATED_KEY not in audit_blob
    assert _ROTATED_KEY[-4:] not in audit_blob
    assert _INITIAL_KEY not in audit_blob
    assert _INITIAL_KEY[-4:] not in audit_blob

    # AC 2: direct test-connection before rediscovery is rejected (422), no HTTP I/O;
    # full refresh + test-connection revalidates using the NEW rotated key.
    seen_auth: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization"))
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-1",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                },
            )
        return httpx.Response(
            200,
            json={"object": "list", "data": [{"id": "openai/gpt-4o", "name": "GPT-4o"}]},
        )

    import socket

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        psvc = _provider_service(
            session, tenant_id=tenant_a, owner_id=admin_a, discovery_client=http_client
        )
        with pytest.raises(ValidationError) as exc_info:
            await psvc.test_connection(ready.id, model="openai/gpt-4o")
        assert exc_info.value.code == "test_model_unknown"
        assert seen_auth == []

        refreshed = await psvc.refresh(ready.id)
        assert refreshed is not None
        assert refreshed.status is LlmProviderStatus.REACHABLE
        assert await list_provider_models(providers) == []

        tested = await psvc.test_connection(ready.id, model="openai/gpt-4o")
        assert tested is not None
        revalidated, _outcome = tested
        assert revalidated.status is LlmProviderStatus.READY
        assert seen_auth == [f"Bearer {_ROTATED_KEY}", f"Bearer {_ROTATED_KEY}"]
        assert len(await list_provider_models(providers)) == 1
        assert await resolve_provider_model(model_id, providers) is not None


async def test_store_secret_upsert_invalidates_provider_evidence_and_keeps_presence_only_hint(
    session: AsyncSession,
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Internal ``store_secret`` upsert (even with default ``include_hint=True``) invalidates."""
    tenant_a, _ = two_tenants
    admin_a = await _make_user(session, tenant_a, "admin@a.test")
    ready, secret_id, secret_name = await _seed_ready_provider(
        session, tenant_id=tenant_a, owner_id=admin_a
    )
    providers = LlmProviderRepository(session, tenant_a)

    # Deliberately omit include_hint=False to prove internal callers cannot leak a tail.
    vault = _secrets_service(session, tenant_id=tenant_a, owner_id=admin_a)
    ref = await vault.store_secret(
        name=secret_name,
        kind=SecretKind.OTHER,
        plaintext=_ROTATED_KEY,
    )
    assert ref.id == secret_id
    assert ref.hint == "****"

    after = await providers.get(ready.id)
    assert after is not None
    _assert_invalidated(after, expect_has_key=True)
    assert await list_provider_models(providers) == []
    assert (
        await resolve_provider_model(make_provider_model_id(ready.id, "openai/gpt-4o"), providers)
        is None
    )

    events = await AuditEventRepository(session, tenant_a).list_recent(limit=20)
    assert any(
        e.action == AuditAction.LLM_PROVIDER_UPDATED.value
        and e.resource_id == str(ready.id)
        and e.metadata.get("validation_invalidated") is True
        for e in events
    )
    audit_blob = repr([(e.action, e.metadata) for e in events])
    assert _ROTATED_KEY not in audit_blob
    assert _ROTATED_KEY[-4:] not in audit_blob
    for ev in events:
        if ev.action == AuditAction.SECRET_CREATED.value and ev.resource_id == str(secret_id):
            assert "hint" not in ev.metadata
            assert ev.metadata.get("has_secret") is True


async def test_delete_secret_invalidates_provider_evidence_and_clears_secret_ref(
    session: AsyncSession,
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    tenant_a, _ = two_tenants
    admin_a = await _make_user(session, tenant_a, "admin@a.test")
    ready, secret_id, _ = await _seed_ready_provider(session, tenant_id=tenant_a, owner_id=admin_a)
    providers = LlmProviderRepository(session, tenant_a)
    model_id = make_provider_model_id(ready.id, "openai/gpt-4o")

    vault = _secrets_service(session, tenant_id=tenant_a, owner_id=admin_a)
    await vault.delete_secret(secret_id)

    assert await SecretRepository(session, tenant_a).get(secret_id) is None
    after = await providers.get(ready.id)
    assert after is not None
    _assert_invalidated(after, expect_has_key=False)
    assert await list_provider_models(providers) == []
    assert await resolve_provider_model(model_id, providers) is None

    events = await AuditEventRepository(session, tenant_a).list_recent(limit=20)
    assert any(
        e.action == AuditAction.SECRET_DELETED.value and e.resource_id == str(secret_id)
        for e in events
    )
    provider_updates = [
        e
        for e in events
        if e.action == AuditAction.LLM_PROVIDER_UPDATED.value and e.resource_id == str(ready.id)
    ]
    assert len(provider_updates) == 1
    assert provider_updates[0].metadata.get("has_api_key") is False
    assert provider_updates[0].metadata.get("reason") == "vault_secret_deleted"
    assert provider_updates[0].metadata.get("validation_invalidated") is True


@pytest.mark.parametrize("mutation", ["store_secret", "rotate_secret_value", "delete_secret"])
async def test_vault_mutation_invalidates_grandfathered_provider_readiness(
    session: AsyncSession,
    two_tenants: tuple[uuid.UUID, uuid.UUID],
    mutation: str,
) -> None:
    """AC 1: migration-grandfathered providers lose grandfathering + readiness."""
    tenant_a, _ = two_tenants
    admin_a = await _make_user(session, tenant_a, "admin@a.test")
    grandfathered, secret_id, secret_name = await _seed_ready_provider(
        session, tenant_id=tenant_a, owner_id=admin_a, grandfathered=True
    )
    providers = LlmProviderRepository(session, tenant_a)
    assert grandfathered.validation_grandfathered is True
    assert is_routable(grandfathered) is True

    vault = _secrets_service(session, tenant_id=tenant_a, owner_id=admin_a)
    if mutation == "store_secret":
        await vault.store_secret(name=secret_name, kind=SecretKind.OTHER, plaintext=_ROTATED_KEY)
    elif mutation == "rotate_secret_value":
        await vault.rotate_secret_value(secret_id, plaintext=_ROTATED_KEY)
    else:
        await vault.delete_secret(secret_id)

    after = await providers.get(grandfathered.id)
    assert after is not None
    _assert_invalidated(after, expect_has_key=(mutation != "delete_secret"))
    assert await list_provider_models(providers) == []


async def test_non_provider_secret_rotation_keeps_masked_hint_and_leaves_providers_untouched(
    session: AsyncSession,
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    tenant_a, _ = two_tenants
    admin_a = await _make_user(session, tenant_a, "admin@a.test")
    ready, _, _ = await _seed_ready_provider(session, tenant_id=tenant_a, owner_id=admin_a)
    vault = _secrets_service(session, tenant_id=tenant_a, owner_id=admin_a)

    mcp_ref = await vault.store_secret(
        name="github-mcp", kind=SecretKind.MCP_AUTH, plaintext="tok-initial-1111"
    )
    rotated = await vault.rotate_secret_value(mcp_ref.id, plaintext="tok-rotated-2222")
    assert rotated.hint == "****2222"

    # Unrelated LLM provider in the same tenant remains READY and routable.
    providers = LlmProviderRepository(session, tenant_a)
    after = await providers.get(ready.id)
    assert after is not None
    assert after.status is LlmProviderStatus.READY
    assert is_routable(after) is True


# ---------------------------------------------------------------------------
# AC 4 Negative tests: tenant isolation (INV-1), non-owner denial (INV-2),
# SQL FOR UPDATE tenant scoping, atomic rollback, and probe/rotation races.
# ---------------------------------------------------------------------------


async def test_cross_tenant_vault_mutations_are_404_and_leave_foreign_provider_ready(
    session: AsyncSession,
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    tenant_a, tenant_b = two_tenants
    admin_a = await _make_user(session, tenant_a, "admin@a.test")
    admin_b = await _make_user(session, tenant_b, "admin@b.test")
    ready_a, secret_a_id, secret_a_name = await _seed_ready_provider(
        session, tenant_id=tenant_a, owner_id=admin_a
    )

    vault_b = _secrets_service(session, tenant_id=tenant_b, owner_id=admin_b)
    with pytest.raises(NotFoundError):
        await vault_b.rotate_secret_value(secret_a_id, plaintext="sk-hijack-0000")
    with pytest.raises(NotFoundError):
        await vault_b.delete_secret(secret_a_id)
    # Storing the same secret name in tenant B must never affect tenant A's provider.
    await vault_b.store_secret(
        name=secret_a_name, kind=SecretKind.OTHER, plaintext="sk-tenant-b-7777"
    )

    after_a = await LlmProviderRepository(session, tenant_a).get(ready_a.id)
    assert after_a is not None
    assert after_a.status is LlmProviderStatus.READY
    assert after_a.api_key_secret_ref == str(secret_a_id)
    assert is_routable(after_a) is True
    assert (
        await _secrets_service(session, tenant_id=tenant_a, owner_id=admin_a).get_secret_plaintext(
            secret_a_id
        )
        == _INITIAL_KEY
    )


async def test_non_owner_same_tenant_vault_mutations_are_404_and_leave_provider_ready(
    session: AsyncSession,
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    tenant_a, _ = two_tenants
    admin_a = await _make_user(session, tenant_a, "admin@a.test", roles=[Role.ADMIN])
    member_a = await _make_user(session, tenant_a, "member@a.test", roles=[Role.MEMBER])
    ready_a, secret_a_id, _ = await _seed_ready_provider(
        session, tenant_id=tenant_a, owner_id=admin_a
    )

    vault_member = _secrets_service(
        session, tenant_id=tenant_a, owner_id=member_a, roles=(Role.MEMBER,)
    )
    with pytest.raises(NotFoundError):
        await vault_member.rotate_secret_value(secret_a_id, plaintext="sk-member-0000")
    with pytest.raises(NotFoundError):
        await vault_member.delete_secret(secret_a_id)

    after_a = await LlmProviderRepository(session, tenant_a).get(ready_a.id)
    assert after_a is not None
    assert after_a.status is LlmProviderStatus.READY
    assert is_routable(after_a) is True


async def test_vault_invalidation_lock_query_is_tenant_scoped_for_update() -> None:
    tenant_id, secret_id = uuid.uuid4(), uuid.uuid4()
    execute = AsyncMock(
        return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))
    )
    repo = LlmProviderRepository(SimpleNamespace(execute=execute), tenant_id)  # type: ignore[arg-type]
    assert await repo.list_by_secret_ref(secret_id, for_update=True) == []
    query = execute.call_args.args[0].compile(dialect=postgresql.dialect())
    sql = str(query)
    assert "FOR UPDATE" in sql
    assert "llm_providers.tenant_id =" in sql
    assert "llm_providers.api_key_secret_ref =" in sql
    assert set(query.params.values()) == {tenant_id, secret_id}


@pytest.mark.parametrize("mutation", ["rotate_secret_value", "delete_secret"])
async def test_vault_mutation_rollback_preserves_secret_and_provider_readiness(
    sessionmaker: async_sessionmaker[AsyncSession],
    mutation: str,
) -> None:
    """AC 1 & AC 4: rolling back after a vault mutation leaves neither partial write."""
    async with sessionmaker() as seed:
        tenant_a = (await TenantRepository(seed).create(name="Rollback Tenant")).id
        admin_a = await _make_user(seed, tenant_a, "admin@rb.test")
        ready, secret_id, _ = await _seed_ready_provider(
            seed, tenant_id=tenant_a, owner_id=admin_a, grandfathered=True
        )
        await seed.commit()

    # 1. Explicit rollback after flushed vault mutation restores both rows atomically.
    async with sessionmaker() as sess:
        vault = _secrets_service(sess, tenant_id=tenant_a, owner_id=admin_a)
        if mutation == "rotate_secret_value":
            await vault.rotate_secret_value(secret_id, plaintext=_ROTATED_KEY)
        else:
            await vault.delete_secret(secret_id)
        flushed_provider = await LlmProviderRepository(sess, tenant_a).get(ready.id)
        assert flushed_provider is not None
        assert flushed_provider.status is LlmProviderStatus.PENDING
        await sess.rollback()

    async with sessionmaker() as verify:
        persisted_provider = await LlmProviderRepository(verify, tenant_a).get(ready.id)
        assert persisted_provider is not None
        assert persisted_provider.status is LlmProviderStatus.READY
        assert persisted_provider.validation_grandfathered is True
        assert persisted_provider.api_key_secret_ref == str(secret_id)
        vault = _secrets_service(verify, tenant_id=tenant_a, owner_id=admin_a)
        assert await vault.get_secret_plaintext(secret_id) == _INITIAL_KEY

    # 2. Failure during audit emit (INV-6 fail-closed) + rollback leaves no partial state.
    class _FailingAudit:
        async def emit(self, **kwargs: object) -> None:
            raise RuntimeError("audit sink failure")

    async with sessionmaker() as sess:
        vault = _secrets_service(
            sess,
            tenant_id=tenant_a,
            owner_id=admin_a,
            audit=_FailingAudit(),  # type: ignore[arg-type]
        )
        with pytest.raises(RuntimeError, match="audit sink failure"):
            if mutation == "rotate_secret_value":
                await vault.rotate_secret_value(secret_id, plaintext=_ROTATED_KEY)
            else:
                await vault.delete_secret(secret_id)
        await sess.rollback()

    async with sessionmaker() as verify:
        persisted_provider = await LlmProviderRepository(verify, tenant_a).get(ready.id)
        assert persisted_provider is not None
        assert persisted_provider.status is LlmProviderStatus.READY
        assert persisted_provider.validation_grandfathered is True
        vault = _secrets_service(verify, tenant_id=tenant_a, owner_id=admin_a)
        assert await vault.get_secret_plaintext(secret_id) == _INITIAL_KEY

    # 3. Failure during provider invalidation + rollback leaves secret unmutated.
    async with sessionmaker() as sess:
        vault = _secrets_service(sess, tenant_id=tenant_a, owner_id=admin_a)
        vault._providers.invalidate_validation_for_secret = AsyncMock(  # type: ignore[method-assign]
            side_effect=RuntimeError("invalidation db failure")
        )
        with pytest.raises(RuntimeError, match="invalidation db failure"):
            if mutation == "rotate_secret_value":
                await vault.rotate_secret_value(secret_id, plaintext=_ROTATED_KEY)
            else:
                await vault.delete_secret(secret_id)
        await sess.rollback()

    async with sessionmaker() as verify:
        persisted_provider = await LlmProviderRepository(verify, tenant_a).get(ready.id)
        assert persisted_provider is not None
        assert persisted_provider.status is LlmProviderStatus.READY
        assert persisted_provider.validation_grandfathered is True
        vault = _secrets_service(verify, tenant_id=tenant_a, owner_id=admin_a)
        assert await vault.get_secret_plaintext(secret_id) == _INITIAL_KEY


async def test_concurrent_probe_then_vault_rotation_invalidates_stale_ready_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 4: a vault rotation arriving during an in-flight probe waits then invalidates."""
    secret_id = uuid.uuid4()
    row = _provider(status=LlmProviderStatus.REACHABLE)
    row = replace(
        row,
        api_key_secret_ref=str(secret_id),
        secret_hint="****",
        validation_checks=provider_svc._discovery_checks(has_key=True, error=None),
    )
    now = datetime.now(UTC)
    envelope = _CIPHER.encrypt(_INITIAL_KEY)
    secret_entity = SimpleNamespace(
        id=secret_id,
        tenant_id=row.tenant_id,
        owner_id=row.owner_id,
        name=f"llm-provider-key:{row.id}",
        kind=SecretKind.OTHER,
        ciphertext=envelope.ciphertext,
        nonce=envelope.nonce,
        key_version=envelope.key_version,
        hint="****",
        created_at=now,
        updated_at=now,
    )

    lock = asyncio.Lock()
    probe_started = asyncio.Event()
    rotation_waiting = asyncio.Event()
    release_probe = asyncio.Event()

    async def get_provider(provider_id: uuid.UUID, *, for_update: bool = False) -> LlmProvider:
        if for_update:
            await lock.acquire()
        return row

    async def list_by_secret_ref(sid: uuid.UUID, *, for_update: bool = False) -> list[LlmProvider]:
        if sid != secret_id:
            return []
        if for_update and not lock.locked():
            await lock.acquire()
        elif for_update:
            rotation_waiting.set()
            await lock.acquire()
        return [row]

    async def set_discovery(provider_id: uuid.UUID, **values: object) -> LlmProvider:
        nonlocal row
        row = replace(row, **values, validation_grandfathered=False)  # type: ignore[arg-type]
        return row

    async def invalidate_for_secret(
        sid: uuid.UUID, *, clear_api_key: bool = False, secret_hint: str | None = None
    ) -> list[LlmProvider]:
        nonlocal row
        if sid != secret_id:
            return []
        row = replace(
            row,
            status=LlmProviderStatus.PENDING,
            validation_checks=[],
            validation_result=None,
            validated_at=None,
            validation_grandfathered=False,
            last_error=None,
            last_error_code=None,
            discovered_models=[],
            last_discovery_at=None,
            api_key_secret_ref=None if clear_api_key else row.api_key_secret_ref,
            secret_hint=None if clear_api_key else (secret_hint or row.secret_hint),
        )
        return [row]

    async def rotate_value(
        sid: uuid.UUID,
        *,
        ciphertext: bytes,
        nonce: bytes,
        key_version: int,
        hint: str,
    ) -> SimpleNamespace:
        secret_entity.ciphertext = ciphertext
        secret_entity.nonce = nonce
        secret_entity.key_version = key_version
        secret_entity.hint = hint
        return secret_entity

    providers_repo = SimpleNamespace(
        get=get_provider,
        set_discovery=set_discovery,
        list_by_secret_ref=list_by_secret_ref,
        invalidate_validation_for_secret=invalidate_for_secret,
    )
    secrets_repo = SimpleNamespace(
        get=AsyncMock(return_value=secret_entity),
        rotate_value=rotate_value,
    )
    audit = SimpleNamespace(emit=AsyncMock())

    p_service = SimpleNamespace(
        _denials=PermissionDeniedContext(
            SimpleNamespace(tenant_id=row.tenant_id, emit=AsyncMock()),  # type: ignore[arg-type]
            principal=Principal(row.owner_id, row.tenant_id, (Role.ADMIN,)),
            request_id="probe-race",
            source_ip="unknown",
        ),
        _require_admin=AsyncMock(),
        _providers=providers_repo,
        _resolve_api_key=AsyncMock(return_value=_INITIAL_KEY),
        _audit=audit,
        _owner_id=row.owner_id,
        _request_id="probe-race",
        _source_ip="unknown",
        _discovery_timeout_seconds=5,
        _user_agent="test",
        _discovery_client=None,
    )
    p_service._visible = lambda *args, **kwargs: provider_svc.LlmProviderService._visible(
        p_service, *args, **kwargs
    )

    v_service = SecretsService.__new__(SecretsService)
    v_service._session = None  # type: ignore[assignment]
    v_service._secrets = secrets_repo  # type: ignore[assignment]
    v_service._providers = providers_repo  # type: ignore[assignment]
    v_service._tenant_id = row.tenant_id
    v_service._owner_id = row.owner_id
    v_service._is_admin = True
    v_service._cipher = _CIPHER
    v_service._audit = audit  # type: ignore[assignment]
    v_service._request_id = "rotate-race"
    v_service._source_ip = "unknown"

    async def probe(**kwargs: object) -> None:
        probe_started.set()
        await release_probe.wait()

    monkeypatch.setattr(provider_svc, "probe_test_connection", probe)

    async def run_probe() -> object:
        try:
            return await provider_svc.LlmProviderService.test_connection(
                p_service, row.id, model="m1"
            )
        finally:
            lock.release()

    async def run_rotation() -> object:
        try:
            return await v_service.rotate_secret_value(secret_id, plaintext=_ROTATED_KEY)
        finally:
            lock.release()

    probing = asyncio.create_task(run_probe())
    await asyncio.wait_for(probe_started.wait(), timeout=2.0)
    rotating = asyncio.create_task(run_rotation())
    try:
        await asyncio.wait_for(rotation_waiting.wait(), timeout=2.0)
        assert not rotating.done()
    finally:
        release_probe.set()
    await asyncio.gather(probing, rotating)

    # Probe committed READY first, then the waiting rotation ran and invalidated it.
    assert row.status is LlmProviderStatus.PENDING
    assert row.validation_checks == []
    assert row.validation_grandfathered is False
    assert is_routable(row) is False
    assert secret_entity.hint == "****"


async def test_concurrent_vault_rotation_then_probe_rejects_invalidated_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 4: a probe arriving during a vault rotation waits and rejects stale catalog."""
    secret_id = uuid.uuid4()
    row = _provider(status=LlmProviderStatus.REACHABLE)
    row = replace(
        row,
        api_key_secret_ref=str(secret_id),
        secret_hint="****",
        validation_checks=provider_svc._discovery_checks(has_key=True, error=None),
    )
    now = datetime.now(UTC)
    envelope = _CIPHER.encrypt(_INITIAL_KEY)
    secret_entity = SimpleNamespace(
        id=secret_id,
        tenant_id=row.tenant_id,
        owner_id=row.owner_id,
        name=f"llm-provider-key:{row.id}",
        kind=SecretKind.OTHER,
        ciphertext=envelope.ciphertext,
        nonce=envelope.nonce,
        key_version=envelope.key_version,
        hint="****",
        created_at=now,
        updated_at=now,
    )

    lock = asyncio.Lock()
    rotation_holding_lock = asyncio.Event()
    probe_waiting = asyncio.Event()
    release_rotation = asyncio.Event()
    probe_called = False

    async def get_provider(provider_id: uuid.UUID, *, for_update: bool = False) -> LlmProvider:
        if for_update:
            if lock.locked():
                probe_waiting.set()
            await lock.acquire()
        return row

    async def list_by_secret_ref(sid: uuid.UUID, *, for_update: bool = False) -> list[LlmProvider]:
        if sid != secret_id:
            return []
        if for_update:
            await lock.acquire()
            rotation_holding_lock.set()
        return [row]

    async def rotate_value(
        sid: uuid.UUID,
        *,
        ciphertext: bytes,
        nonce: bytes,
        key_version: int,
        hint: str,
    ) -> SimpleNamespace:
        await release_rotation.wait()
        secret_entity.ciphertext = ciphertext
        secret_entity.nonce = nonce
        secret_entity.key_version = key_version
        secret_entity.hint = hint
        return secret_entity

    async def invalidate_for_secret(
        sid: uuid.UUID, *, clear_api_key: bool = False, secret_hint: str | None = None
    ) -> list[LlmProvider]:
        nonlocal row
        row = replace(
            row,
            status=LlmProviderStatus.PENDING,
            validation_checks=[],
            validation_result=None,
            validated_at=None,
            validation_grandfathered=False,
            last_error=None,
            last_error_code=None,
            discovered_models=[],
            last_discovery_at=None,
            secret_hint=secret_hint or row.secret_hint,
        )
        return [row]

    providers_repo = SimpleNamespace(
        get=get_provider,
        list_by_secret_ref=list_by_secret_ref,
        invalidate_validation_for_secret=invalidate_for_secret,
    )
    secrets_repo = SimpleNamespace(
        get=AsyncMock(return_value=secret_entity),
        rotate_value=rotate_value,
    )
    audit = SimpleNamespace(emit=AsyncMock())

    p_service = SimpleNamespace(
        _denials=PermissionDeniedContext(
            SimpleNamespace(tenant_id=row.tenant_id, emit=AsyncMock()),  # type: ignore[arg-type]
            principal=Principal(row.owner_id, row.tenant_id, (Role.ADMIN,)),
            request_id="probe-after-rotate",
            source_ip="unknown",
        ),
        _require_admin=AsyncMock(),
        _providers=providers_repo,
        _resolve_api_key=AsyncMock(return_value=_ROTATED_KEY),
        _audit=audit,
        _owner_id=row.owner_id,
        _request_id="probe-after-rotate",
        _source_ip="unknown",
        _discovery_timeout_seconds=5,
        _user_agent="test",
        _discovery_client=None,
    )
    p_service._visible = lambda *args, **kwargs: provider_svc.LlmProviderService._visible(
        p_service, *args, **kwargs
    )

    v_service = SecretsService.__new__(SecretsService)
    v_service._session = None  # type: ignore[assignment]
    v_service._secrets = secrets_repo  # type: ignore[assignment]
    v_service._providers = providers_repo  # type: ignore[assignment]
    v_service._tenant_id = row.tenant_id
    v_service._owner_id = row.owner_id
    v_service._is_admin = True
    v_service._cipher = _CIPHER
    v_service._audit = audit  # type: ignore[assignment]
    v_service._request_id = "rotate-first"
    v_service._source_ip = "unknown"

    async def probe(**kwargs: object) -> None:
        nonlocal probe_called
        probe_called = True

    monkeypatch.setattr(provider_svc, "probe_test_connection", probe)

    async def run_rotation() -> object:
        try:
            return await v_service.rotate_secret_value(secret_id, plaintext=_ROTATED_KEY)
        finally:
            lock.release()

    async def run_probe() -> object:
        try:
            return await provider_svc.LlmProviderService.test_connection(
                p_service, row.id, model="m1"
            )
        finally:
            lock.release()

    rotating = asyncio.create_task(run_rotation())
    try:
        await asyncio.wait_for(rotation_holding_lock.wait(), timeout=2.0)
        probing = asyncio.create_task(run_probe())
        await asyncio.wait_for(probe_waiting.wait(), timeout=2.0)
        assert not probing.done()
    finally:
        release_rotation.set()
    await rotating
    with pytest.raises(ValidationError) as exc_info:
        await probing
    assert exc_info.value.code == "test_model_unknown"
    assert probe_called is False
    assert row.status is LlmProviderStatus.PENDING
    assert is_routable(row) is False
