"""Tests for immutable hash-verified analytical Python runtime profiles (#1067)."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import jsonschema
import pytest
import pytest_asyncio
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db_session
from app.auth import hash_password
from app.core.config import _DEFAULT_SANDBOX_PREINSTALLED_PACKAGES
from app.db.repositories import (
    AuditEventRepository,
    ChatSessionRepository,
    CodeRunRepository,
    TenantRepository,
    TenantSandboxPolicyRepository,
    UserRepository,
)
from app.domain.entities import CodeRunStatus, ResourceUsage, Role
from app.main import create_app
from app.sandbox.accounting import InMemorySandboxAccounting
from app.sandbox.profiles import (
    RuntimeProfileCatalog,
    RuntimeProfileError,
    compute_manifest_sha256,
    list_runtime_profiles,
    resolve_runtime_profile,
    verify_runtime_profile_manifest,
)
from app.sandbox.runner import HttpSandboxRunner
from app.sandbox.service import SandboxService
from app.sandbox.spec import RunResult, RunSpec, SandboxSessionSpec
from tests._db_helpers import copy_sqlite_schema
from tests._sandbox_helpers import sandbox_settings

import app.db.models  # noqa: F401  isort: skip

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EXEC_PROFILES_DIR = _REPO_ROOT / "sandbox_exec" / "profiles"
_RUNNER_PROFILES_DIR = _REPO_ROOT / "sandbox_runner" / "lumen_sandbox_runner" / "profile_manifests"
_BACKEND_PROFILES_DIR = _REPO_ROOT / "backend" / "app" / "sandbox" / "profile_manifests"
_ANALYTICS_REQS = _REPO_ROOT / "sandbox_exec" / "requirements-analytics.txt"
_ANALYTICS_DOCKERFILE = _REPO_ROOT / "sandbox_exec" / "Dockerfile.analytics"
_COMPOSE = _REPO_ROOT / "docker-compose.yml"
_OPENAPI = _REPO_ROOT / "contracts" / "openapi.yaml"

_DIGEST = "sha256:" + "a" * 64


# --- Profile manifest verification & drift guards ----------------------------


def test_profile_manifests_are_byte_identical_across_all_three_tiers() -> None:
    """Drift guard: sandbox_exec, sandbox_runner, and backend carry identical manifests."""
    expected = ("base.json", "python-data-science.json")
    for filename in expected:
        exec_bytes = (_EXEC_PROFILES_DIR / filename).read_bytes()
        runner_bytes = (_RUNNER_PROFILES_DIR / filename).read_bytes()
        backend_bytes = (_BACKEND_PROFILES_DIR / filename).read_bytes()
        assert exec_bytes == runner_bytes, f"{filename} drifted between sandbox_exec and runner"
        assert exec_bytes == backend_bytes, f"{filename} drifted between sandbox_exec and backend"


def test_base_profile_matches_default_preinstalled_packages() -> None:
    base = resolve_runtime_profile("base")
    assert resolve_runtime_profile("python-base") == base
    normalized_default = tuple(
        pin.replace("et_xmlfile==", "et-xmlfile==")
        for pin in _DEFAULT_SANDBOX_PREINSTALLED_PACKAGES
    )
    assert base.package_pins() == normalized_default


def test_analytics_profile_and_requirements_file_have_exact_hash_parity() -> None:
    """Drift guard: requirements-analytics.txt hashes and pins match python-data-science.json."""
    profile = resolve_runtime_profile("analytics")
    assert profile.profile_id == "python-data-science"
    assert profile.allow_runtime_installs is False
    assert profile.duckdb_external_access is False
    names = {pkg.name for pkg in profile.packages}
    assert {
        "numpy",
        "pandas",
        "scipy",
        "pyarrow",
        "duckdb",
        "polars",
        "matplotlib",
        "openpyxl",
    } <= names

    raw_text = _ANALYTICS_REQS.read_text(encoding="utf-8")
    joined: list[str] = []
    buf = ""
    for line in raw_text.splitlines():
        clean = line.split("#", 1)[0].strip()
        if not clean:
            continue
        if clean.endswith("\\"):
            buf += clean[:-1].strip() + " "
        else:
            joined.append((buf + clean).strip())
            buf = ""
    parsed: dict[str, tuple[str, str]] = {}
    for entry in joined:
        match = re.fullmatch(r"([a-z0-9._-]+)==([^\s]+)\s+--hash=sha256:([0-9a-f]{64})", entry)
        assert match is not None, f"unhashed or malformed lock entry: {entry!r}"
        parsed[match.group(1)] = (match.group(2), match.group(3))

    expected = {pkg.name: (pkg.version, pkg.sha256) for pkg in profile.packages}
    assert parsed == expected


def test_analytics_dockerfile_and_compose_enforce_digest_hashes_and_non_root() -> None:
    profile = resolve_runtime_profile("python-data-science")
    body = _ANALYTICS_DOCKERFILE.read_text(encoding="utf-8")

    from_lines = [line for line in body.splitlines() if line.strip().upper().startswith("FROM ")]
    assert len(from_lines) == 1
    assert "@sha256:" in from_lines[0]
    assert ":latest" not in from_lines[0]
    assert "--require-hashes" in body
    assert "--only-binary=:all:" in body
    assert "--no-deps" in body
    assert "LUMEN_DUCKDB_DISABLE_EXTERNAL_ACCESS=1" in body
    assert profile.manifest_sha256 in body
    assert "\nUSER sandbox" in body

    compose = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))
    svc = compose["services"]["sandbox-exec-analytics-image"]
    assert svc["image"] == profile.image_reference
    assert svc["build"]["dockerfile"] == "Dockerfile.analytics"
    assert svc["network_mode"] == "none"
    assert "sandbox" in svc["profiles"]


def test_unknown_and_tampered_profiles_fail_closed() -> None:
    with pytest.raises(RuntimeProfileError, match="unknown"):
        resolve_runtime_profile("nonexistent-profile")

    raw = json.loads((_BACKEND_PROFILES_DIR / "python-data-science.json").read_text("utf-8"))
    tampered = copy.deepcopy(raw)
    tampered["packages"][0]["sha256"] = "0" * 64
    with pytest.raises(RuntimeProfileError, match="hash mismatch"):
        verify_runtime_profile_manifest(tampered)

    duckdb_open = copy.deepcopy(raw)
    duckdb_open["duckdb_external_access"] = True
    duckdb_open["manifest_sha256"] = compute_manifest_sha256(duckdb_open)
    with pytest.raises(RuntimeProfileError, match="DuckDB external access"):
        verify_runtime_profile_manifest(duckdb_open)

    sdist = copy.deepcopy(raw)
    sdist["packages"][0]["filename"] = "contourpy-1.3.3.tar.gz"
    sdist["manifest_sha256"] = compute_manifest_sha256(sdist)
    with pytest.raises(RuntimeProfileError, match="binary wheel"):
        verify_runtime_profile_manifest(sdist)


def test_settings_validates_and_normalizes_sandbox_runtime_profile() -> None:
    settings = sandbox_settings(SANDBOX_RUNTIME_PROFILE="analytics")
    assert settings.sandbox_runtime_profile == "python-data-science"

    base_settings = sandbox_settings(SANDBOX_RUNTIME_PROFILE="python-base")
    assert base_settings.sandbox_runtime_profile == "base"

    with pytest.raises(ValueError, match="SANDBOX_RUNTIME_PROFILE"):
        sandbox_settings(SANDBOX_RUNTIME_PROFILE="unknown-runtime")


# --- Runner wire propagation -------------------------------------------------


async def test_http_sandbox_runner_forwards_and_parses_runtime_profile() -> None:
    calls: list[dict[str, object]] = []
    analytics = resolve_runtime_profile("python-data-science")

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        if request.method == "PUT":
            return httpx.Response(200, json={"status": "active"})
        return httpx.Response(
            200,
            json={
                "status": "succeeded",
                "exit_code": 0,
                "stdout": "ok\n",
                "stderr": "",
                "duration_ms": 5,
                "image_digest": f"lumen-sandbox-exec-analytics@{_DIGEST}",
                "runtime_profile": "python-data-science",
                "runtime_profile_manifest_sha256": analytics.manifest_sha256,
                "resolved_packages": list(analytics.resolved_manifest()),
            },
        )

    runner = HttpSandboxRunner(
        "http://sandbox-runner", legacy_wire=True, transport=httpx.MockTransport(handler)
    )
    session = SandboxSessionSpec(
        sandbox_session_id=uuid4(),
        generation=1,
        image=f"lumen-sandbox-exec-analytics@{_DIGEST}",
        runtime="runsc",
        profile="hardened",
        runtime_profile="python-data-science",
    )
    result = await runner.execute(
        session,
        RunSpec(code="print('ok')", runtime_profile="python-data-science"),
    )

    assert [body["runtime_profile"] for body in calls] == [
        "python-data-science",
        "python-data-science",
    ]
    assert result.runtime_profile == "python-data-science"
    assert result.runtime_profile_manifest_sha256 == analytics.manifest_sha256
    assert len(result.resolved_packages) == len(analytics.packages)


# --- SandboxService provenance & fail-closed install gating ------------------


class _FakeRunner:
    def __init__(self, *, result: RunResult | None = None) -> None:
        self.calls: list[tuple[SandboxSessionSpec, RunSpec]] = []
        self._result = result

    async def ensure_session(self, session: SandboxSessionSpec) -> None:
        del session

    async def execute(self, session: SandboxSessionSpec, run: RunSpec) -> RunResult:
        self.calls.append((session, run))
        return self._result or RunResult(
            status=CodeRunStatus.SUCCEEDED,
            exit_code=0,
            stdout="ok\n",
            stderr="",
            duration_ms=8,
            image_digest=session.image,
            runtime_profile=session.runtime_profile,
            resource_usage=ResourceUsage(output_bytes=3),
        )

    async def reset_session(
        self, previous: SandboxSessionSpec, replacement: SandboxSessionSpec
    ) -> None:
        del previous, replacement

    async def close_session(self, session: SandboxSessionSpec) -> None:
        del session

    async def cancel(self, session: SandboxSessionSpec, execution_id: UUID) -> None:
        del session, execution_id


class _FakeStore:
    async def put_object(self, key: str, data: bytes, *, content_type: str) -> None:
        del key, data, content_type

    async def delete_object(self, key: str) -> None:
        del key


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


async def test_analytics_profile_admits_arrow_duckdb_offline_and_records_provenance(
    db_session: AsyncSession,
) -> None:
    tenant = (await TenantRepository(db_session).create(name="Acme")).id
    owner = (
        await UserRepository(db_session, tenant).create(
            email="analyst@acme.test",
            password_hash=hash_password("pw"),
            roles=[Role.MEMBER],
        )
    ).id
    chat = (
        await ChatSessionRepository(db_session, tenant).create(
            owner_id=owner, title="c", model="test-model"
        )
    ).id
    await TenantSandboxPolicyRepository(db_session, tenant).upsert(
        enabled=True,
        allowed_packages=(),
        denied_packages=(),
        egress_allowed=False,
        egress_allowlist=(),
        max_runtime_s=30,
        max_memory_mb=512,
        daily_runtime_cap_s=3600,
        max_concurrency=2,
        updated_by=owner,
    )
    run = await CodeRunRepository(db_session, tenant).create(
        owner_id=owner,
        code="import duckdb, pyarrow, polars; print('ok')",
        session_id=chat,
        requested_packages=("pyarrow", "duckdb", "polars", "scipy"),
    )
    await db_session.commit()

    settings = sandbox_settings(
        SANDBOX_RUNTIME_PROFILE="analytics",
        SANDBOX_IMAGE=f"lumen-sandbox-exec-analytics@{_DIGEST}",
    )
    runner = _FakeRunner()
    service = SandboxService(
        tenant_id=tenant,
        owner_id=owner,
        runner=runner,
        object_store=_FakeStore(),  # type: ignore[arg-type]
        settings=settings,
        accounting=InMemorySandboxAccounting(),
    )
    outcome = await service.execute_outcome(db_session, run.id)
    await db_session.commit()

    assert outcome.status is CodeRunStatus.SUCCEEDED
    # Zero runtime installs requested from runner: all four are prebaked in python-data-science.
    assert len(runner.calls) == 1
    session_spec, run_spec = runner.calls[0]
    assert session_spec.runtime_profile == "python-data-science"
    assert run_spec.packages == ()
    assert run_spec.runtime_profile == "python-data-science"

    persisted = await CodeRunRepository(db_session, tenant).get(run.id)
    assert persisted is not None
    assert persisted.runtime_profile == "python-data-science"
    assert persisted.image_digest == f"lumen-sandbox-exec-analytics@{_DIGEST}"
    assert persisted.resolved_packages is not None
    assert {"pyarrow", "duckdb", "polars", "scipy"} <= {
        entry["name"] for entry in persisted.resolved_packages
    }

    events = await AuditEventRepository(db_session, tenant).list_recent(limit=20)
    started = next(ev for ev in events if ev.action == "code_run.started")
    finished = next(ev for ev in events if ev.action == "code_run.finished")
    analytics = resolve_runtime_profile("python-data-science")
    assert started.metadata["runtime_profile"] == "python-data-science"
    assert started.metadata["runtime_profile_manifest_sha256"] == analytics.manifest_sha256
    assert finished.metadata["runtime_profile"] == "python-data-science"
    assert finished.metadata["runtime_profile_manifest_sha256"] == analytics.manifest_sha256


async def test_analytics_profile_refuses_runtime_package_install_even_with_wildcard_allow(
    db_session: AsyncSession,
) -> None:
    tenant = (await TenantRepository(db_session).create(name="Acme")).id
    owner = (
        await UserRepository(db_session, tenant).create(
            email="analyst2@acme.test",
            password_hash=hash_password("pw"),
            roles=[Role.MEMBER],
        )
    ).id
    chat = (
        await ChatSessionRepository(db_session, tenant).create(
            owner_id=owner, title="c", model="test-model"
        )
    ).id
    await TenantSandboxPolicyRepository(db_session, tenant).upsert(
        enabled=True,
        allowed_packages=("*",),
        denied_packages=(),
        egress_allowed=False,
        egress_allowlist=(),
        max_runtime_s=30,
        max_memory_mb=512,
        daily_runtime_cap_s=3600,
        max_concurrency=2,
        updated_by=owner,
    )
    run = await CodeRunRepository(db_session, tenant).create(
        owner_id=owner,
        code="import requests",
        session_id=chat,
        requested_packages=("requests",),
    )
    await db_session.commit()

    settings = sandbox_settings(
        SANDBOX_RUNTIME_PROFILE="python-data-science",
        SANDBOX_IMAGE=f"lumen-sandbox-exec-analytics@{_DIGEST}",
    )
    runner = _FakeRunner()
    service = SandboxService(
        tenant_id=tenant,
        owner_id=owner,
        runner=runner,
        object_store=_FakeStore(),  # type: ignore[arg-type]
        settings=settings,
        accounting=InMemorySandboxAccounting(),
    )
    outcome = await service.execute_outcome(db_session, run.id)
    assert outcome.status is CodeRunStatus.DENIED
    assert runner.calls == []


# --- Admin governance endpoint & CodeRun API contract ------------------------


@pytest_asyncio.fixture
async def api_sessionmaker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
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
            tenant = await TenantRepository(seed).create(name="Acme")
            admin = await UserRepository(seed, tenant.id).create(
                email="admin@acme.test",
                password_hash=hash_password("devpassword"),
                roles=[Role.ADMIN],
            )
            member = await UserRepository(seed, tenant.id).create(
                email="member@acme.test",
                password_hash=hash_password("devpassword"),
                roles=[Role.MEMBER],
            )
            run = await CodeRunRepository(seed, tenant.id).create(
                owner_id=member.id, code="print('hi')"
            )
            await CodeRunRepository(seed, tenant.id).mark_terminal(
                run.id,
                status=CodeRunStatus.SUCCEEDED,
                finished_at=datetime.now(UTC),
                stdout="hi\n",
                exit_code=0,
                duration_ms=10,
                image_digest=f"lumen-sandbox-exec-analytics@{_DIGEST}",
                runtime_profile="python-data-science",
                termination_reason="completed",
            )
            await seed.commit()
            factory._seeded = (admin.email, member.email, run.id)  # type: ignore[attr-defined]
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def api_app(api_sessionmaker: async_sessionmaker[AsyncSession]) -> Iterator[FastAPI]:
    app = create_app()

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with api_sessionmaker() as session:
            yield session

    app.dependency_overrides[get_db_session] = override_db
    try:
        yield app
    finally:
        app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def api_client(api_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=api_app), base_url="http://test") as client:
        yield client


async def _login(client: AsyncClient, email: str) -> str:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": "devpassword"})
    assert resp.status_code == 200
    return str(resp.json()["access_token"])


async def test_admin_sandbox_profiles_visibility_and_rbac_and_openapi(
    api_client: AsyncClient, api_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    admin_email, member_email, run_id = api_sessionmaker._seeded  # type: ignore[attr-defined]
    spec = yaml.safe_load(_OPENAPI.read_text(encoding="utf-8"))
    schemas = spec["components"]["schemas"]

    # INV-4: unauthenticated -> 401
    assert (await api_client.get("/api/v1/admin/sandbox-profiles")).status_code == 401

    # INV-5: non-admin -> 403
    member_token = await _login(api_client, member_email)
    assert (
        await api_client.get(
            "/api/v1/admin/sandbox-profiles",
            headers={"Authorization": f"Bearer {member_token}"},
        )
    ).status_code == 403

    # Admin -> 200 and matches OpenAPI schema
    admin_token = await _login(api_client, admin_email)
    resp = await api_client.get(
        "/api/v1/admin/sandbox-profiles",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    jsonschema.validate(
        body, {**schemas["SandboxRuntimeProfiles"], "components": {"schemas": schemas}}
    )
    assert body["active_runtime_profile"] == "base"
    assert {p["profile_id"] for p in body["profiles"]} == {
        p.profile_id for p in list_runtime_profiles()
    }

    # GET /code-runs/{id} exposes runtime_profile and validates against OpenAPI CodeRun schema
    run_resp = await api_client.get(
        f"/api/v1/code-runs/{run_id}",
        headers={"Authorization": f"Bearer {member_token}"},
    )
    assert run_resp.status_code == 200, run_resp.text
    run_body = run_resp.json()
    assert run_body["runtime_profile"] == "python-data-science"
    jsonschema.validate(run_body, {**schemas["CodeRun"], "components": {"schemas": schemas}})


def test_catalog_load_fails_closed_on_tampered_file(tmp_path: Path) -> None:
    raw = json.loads((_BACKEND_PROFILES_DIR / "base.json").read_text("utf-8"))
    raw["display_name"] = "tampered"
    (tmp_path / "base.json").write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(RuntimeProfileError, match="hash mismatch"):
        RuntimeProfileCatalog.load(tmp_path)


def test_replace_helper_preserves_immutability() -> None:
    profile = resolve_runtime_profile("python-data-science")
    updated = replace(profile, display_name="copy")
    assert updated.display_name == "copy"
    assert profile.display_name != "copy"
