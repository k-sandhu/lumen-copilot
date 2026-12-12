"""Reusable sandbox lifecycle/execution service tests (ADR-0020, issue #457)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import null, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import Settings
from app.core.errors import ConflictError, NotFoundError
from app.db.repositories import (
    ArtifactRepository,
    AuditEventRepository,
    ChatSessionRepository,
    CodeRunRepository,
    SandboxSessionRepository,
    TenantRepository,
    TenantSandboxPolicyRepository,
    UserRepository,
)
from app.domain.entities import CodeRunStatus, ResourceUsage, Role, SandboxSessionStatus
from app.sandbox.accounting import InMemorySandboxAccounting
from app.sandbox.service import (
    SandboxDisabledError,
    SandboxReadService,
    SandboxService,
    SandboxSessionService,
)
from app.sandbox.spec import OutputFile, RunResult, RunSpec, SandboxSessionSpec, StagedInput
from app.storage.keys import build_artifact_key
from tests._audit_helpers import denial_context_from_session
from tests._db_helpers import copy_sqlite_schema
from tests._sandbox_helpers import sandbox_settings

import app.db.models  # noqa: F401  isort: skip


class _FakeStore:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    async def put_artifact(
        self,
        tenant_id: str,
        data: bytes,
        content_type: str,
        filename: str,
        *,
        object_id: str | None = None,
    ) -> object:
        from app.storage.object_store import StoredObject

        key = build_artifact_key(tenant_id, data, filename, object_id=object_id)
        self.objects[(tenant_id, key)] = data
        return StoredObject(
            key=key,
            sha256=key.split("/")[-2],
            size_bytes=len(data),
            content_type=content_type,
        )

    async def get_artifact(self, tenant_id: str, key: str) -> bytes:
        return self.objects[(tenant_id, key)]

    async def delete_artifact(self, tenant_id: str, key: str) -> None:
        self.objects.pop((tenant_id, key), None)


class _FakeRunner:
    def __init__(
        self,
        *,
        result: RunResult | None = None,
        raises: Exception | None = None,
        ensure_raises: Exception | None = None,
    ) -> None:
        self.result = result or RunResult(
            status=CodeRunStatus.SUCCEEDED,
            exit_code=0,
            stdout="ok",
            stderr="",
            duration_ms=12,
            image_digest="python@sha256:runtime",
            resource_usage=ResourceUsage(output_bytes=2),
        )
        self.raises = raises
        self.ensure_raises = ensure_raises
        self.ensured: list[SandboxSessionSpec] = []
        self.executions: list[tuple[SandboxSessionSpec, RunSpec]] = []
        self.resets: list[tuple[SandboxSessionSpec, SandboxSessionSpec]] = []
        self.closed: list[SandboxSessionSpec] = []
        self.cancelled: list[tuple[SandboxSessionSpec, UUID]] = []

    async def ensure_session(self, value: SandboxSessionSpec) -> None:
        self.ensured.append(value)
        if self.ensure_raises is not None:
            raise self.ensure_raises

    async def execute(self, value: SandboxSessionSpec, run: RunSpec) -> RunResult:
        self.executions.append((value, run))
        if self.raises is not None:
            raise self.raises
        return self.result

    async def reset_session(
        self, previous: SandboxSessionSpec, replacement: SandboxSessionSpec
    ) -> None:
        self.resets.append((previous, replacement))

    async def close_session(self, value: SandboxSessionSpec) -> None:
        self.closed.append(value)

    async def cancel(self, value: SandboxSessionSpec, execution_id: UUID) -> None:
        self.cancelled.append((value, execution_id))


@pytest_asyncio.fixture
async def session(durable_audit_ledger) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as value:
            value.info["durable_audit_ledger"] = durable_audit_ledger
            yield value
    finally:
        await engine.dispose()


async def _principal_chat(
    session: AsyncSession, *, name: str = "Acme", email: str = "alice@acme.test"
) -> tuple[UUID, UUID, UUID]:
    tenant = await TenantRepository(session).create(name=name)
    owner = await UserRepository(session, tenant.id).create(
        email=email, password_hash="h", roles=[Role.MEMBER]
    )
    chat = await ChatSessionRepository(session, tenant.id).create(
        owner_id=owner.id, model="openrouter:test/model"
    )
    return tenant.id, owner.id, chat.id


async def _enable(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    allowed: tuple[str, ...] = (),
    denied: tuple[str, ...] = (),
) -> None:
    await TenantSandboxPolicyRepository(session, tenant_id).upsert(
        enabled=True,
        allowed_packages=allowed,
        denied_packages=denied,
        egress_allowed=False,
        egress_allowlist=(),
        max_runtime_s=30,
        max_memory_mb=512,
        daily_runtime_cap_s=3600,
        max_concurrency=2,
        updated_by=None,
    )


async def test_staged_lineage_is_owner_and_generation_bound(session: AsyncSession) -> None:
    tenant, owner, chat = await _principal_chat(session)
    other_tenant, other_owner, _ = await _principal_chat(
        session, name="Other", email="other@example.test"
    )
    repo = SandboxSessionRepository(session, tenant)
    current = await repo.get_or_create(owner_id=owner, chat_session_id=chat, image_digest="python")
    first, second = uuid4(), uuid4()
    assert await repo.merge_staged_lineage(current.id, owner, current.generation, (first,)) == (
        first,
    )
    assert await repo.merge_staged_lineage(
        current.id, owner, current.generation, (first, second)
    ) == tuple(sorted((first, second)))
    assert await repo.staged_lineage(current.id, other_owner, current.generation) is None
    assert (
        await SandboxSessionRepository(session, other_tenant).staged_lineage(
            current.id, owner, current.generation
        )
        is None
    )
    with pytest.raises(ValueError, match="lineage"):
        await repo.merge_staged_lineage(
            current.id, owner, current.generation, tuple(uuid4() for _ in range(65))
        )
    replacement = await repo.advance_generation(current.id, expected_generation=current.generation)
    assert replacement is not None
    lineage = await repo.staged_lineage(current.id, owner, replacement.generation)
    assert lineage is not None and lineage.roots == ()
    assert await repo.merge_staged_lineage(current.id, owner, current.generation, (first,)) is None
    await session.execute(
        update(app.db.models.SandboxSession)
        .where(app.db.models.SandboxSession.id == current.id)
        .values(staged_lineage_roots=null())
    )
    legacy = await repo.staged_lineage(current.id, owner, replacement.generation)
    assert legacy is not None and legacy.roots is None
    assert (
        await repo.merge_staged_lineage(current.id, owner, replacement.generation, (first,)) is None
    )


async def test_staging_refuses_missing_release_and_closes_previously_staged_generation(
    session: AsyncSession,
) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    runner = _FakeRunner()
    service = _service(tenant, owner, runner, _FakeStore())
    run = await _run(session, tenant, owner, chat)
    outcome = await service.execute_outcome(
        session, run.id, inputs=(StagedInput(uuid4(), "data.csv", b"private"),)
    )
    assert outcome.status is CodeRunStatus.DENIED
    assert not runner.ensured and not runner.executions

    repo = SandboxSessionRepository(session, tenant)
    current = await repo.get_or_create(owner_id=owner, chat_session_id=chat, image_digest="python")
    await repo.merge_staged_lineage(current.id, owner, current.generation, (uuid4(),))
    later = await _run(session, tenant, owner, chat)
    assert (await service.execute_outcome(session, later.id)).status is CodeRunStatus.DENIED
    assert len(runner.closed) == 1
    assert not runner.executions


@pytest.mark.parametrize("reset_before_lineage_read", [False, True])
async def test_lineage_denial_never_closes_a_replacement_generation(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    reset_before_lineage_read: bool,
) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    runner = _FakeRunner()
    service = _service(tenant, owner, runner, _FakeStore())
    repo = SandboxSessionRepository(session, tenant)
    prior = await repo.get_or_create(owner_id=owner, chat_session_id=chat, image_digest="python")
    if not reset_before_lineage_read:
        await repo.merge_staged_lineage(prior.id, owner, prior.generation, (uuid4(),))
    original = SandboxSessionRepository.staged_lineage

    async def race(self, session_id, owner_id, generation):
        if reset_before_lineage_read:
            await repo.advance_generation(prior.id, expected_generation=prior.generation)
        lineage = await original(self, session_id, owner_id, generation)
        if not reset_before_lineage_read:
            await repo.advance_generation(prior.id, expected_generation=prior.generation)
        return lineage

    monkeypatch.setattr(SandboxSessionRepository, "staged_lineage", race)
    run = await _run(session, tenant, owner, chat)
    result = await service.execute_outcome(session, run.id)
    assert result.status is CodeRunStatus.DENIED
    assert not runner.executions
    assert [item.generation for item in runner.closed] == (
        [] if reset_before_lineage_read else [prior.generation]
    )
    latest = await repo.get_for_chat(chat)
    assert latest is not None and latest.generation == prior.generation + 1
    assert latest.status.value == "active"


def _service(
    tenant: UUID,
    owner: UUID,
    runner: _FakeRunner,
    store: _FakeStore,
    accounting: InMemorySandboxAccounting | None = None,
    *,
    settings: Settings | None = None,
) -> SandboxService:
    return SandboxService(
        tenant_id=tenant,
        owner_id=owner,
        runner=runner,
        object_store=store,  # type: ignore[arg-type]
        settings=settings or sandbox_settings(),
        # Admission accounting is fail-closed Redis in production (#589);
        # tests run the in-memory implementation of the same protocol.
        accounting=accounting or InMemorySandboxAccounting(),
    )


async def _run(
    session: AsyncSession,
    tenant: UUID,
    owner: UUID,
    chat: UUID,
    *,
    code: str = "print('ok')",
    packages: tuple[str, ...] = (),
):
    return await CodeRunRepository(session, tenant).create(
        owner_id=owner,
        session_id=chat,
        code=code,
        requested_packages=packages,
    )


async def _actions(session: AsyncSession, tenant: UUID) -> list[str]:
    return [value.action for value in await AuditEventRepository(session, tenant).list_recent()]


async def test_repeated_runs_reuse_same_chat_session_and_generation(
    session: AsyncSession,
) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    runner, store = _FakeRunner(), _FakeStore()
    service = _service(tenant, owner, runner, store)

    first = await _run(session, tenant, owner, chat, code="open('/workspace/a','w').write('x')")
    second = await _run(session, tenant, owner, chat, code="print(open('/workspace/a').read())")
    assert await service.execute(session, first.id) is CodeRunStatus.SUCCEEDED
    assert await service.execute(session, second.id) is CodeRunStatus.SUCCEEDED

    persisted_first = await CodeRunRepository(session, tenant).get(first.id)
    persisted_second = await CodeRunRepository(session, tenant).get(second.id)
    assert persisted_first is not None and persisted_second is not None
    assert persisted_first.sandbox_session_id == persisted_second.sandbox_session_id
    assert persisted_first.sandbox_generation == persisted_second.sandbox_generation == 1
    assert [value.sandbox_session_id for value, _ in runner.executions] == [
        persisted_first.sandbox_session_id,
        persisted_first.sandbox_session_id,
    ]
    assert (await _actions(session, tenant)).count("sandbox_session.created") == 1


async def test_different_chats_receive_different_sandboxes(session: AsyncSession) -> None:
    tenant, owner, first_chat = await _principal_chat(session)
    second_chat = await ChatSessionRepository(session, tenant).create(
        owner_id=owner, model="openrouter:test/model"
    )
    await _enable(session, tenant)
    runner, store = _FakeRunner(), _FakeStore()
    service = _service(tenant, owner, runner, store)

    for chat in (first_chat, second_chat.id):
        value = await _run(session, tenant, owner, chat)
        await service.execute(session, value.id)

    assert runner.executions[0][0].sandbox_session_id != runner.executions[1][0].sandbox_session_id


async def test_allowed_packages_reach_runner_canonicalized(session: AsyncSession) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant, allowed=("numpy", "pandas"))
    runner, store = _FakeRunner(), _FakeStore()
    value = await _run(
        session,
        tenant,
        owner,
        chat,
        packages=("NumPy==2.1.0", "pandas[excel]>=2"),
    )

    assert (
        await _service(tenant, owner, runner, store).execute(session, value.id)
        is CodeRunStatus.SUCCEEDED
    )
    assert runner.executions[0][1].packages == ("numpy==2.1.0", "pandas[excel]>=2")


async def test_preinstalled_package_runs_on_an_empty_allow_list_without_an_install(
    session: AsyncSession,
) -> None:
    """Issue #504: what the execution image ships needs no install, so no grant.

    Every tenant starts with ``allowed_packages=()`` (deny-by-default, #233) and the
    sandbox never has a network, so before this a plain ``packages=["pandas"]`` was
    DENIED with no install path anyone could offer. pandas is baked into
    ``lumen-sandbox-exec``; the run is admitted and the runner is asked to install
    NOTHING — which is what makes it work on a deploy with no route to PyPI.
    """
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant, allowed=())
    runner, store = _FakeRunner(), _FakeStore()
    value = await _run(session, tenant, owner, chat, packages=("pandas", "matplotlib>=3"))

    assert (
        await _service(tenant, owner, runner, store).execute(session, value.id)
        is CodeRunStatus.SUCCEEDED
    )
    assert runner.executions[0][1].packages == ()


async def test_hardened_packages_and_audit_remain_governed(session: AsyncSession) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant, allowed=("*",), denied=("NumPy<1",))
    settings = sandbox_settings(
        SANDBOX_PROFILE="hardened",
        SANDBOX_RUNTIME="runsc",
        SANDBOX_IMAGE="sandbox-exec@sha256:" + "a" * 64,
    )
    runner = _FakeRunner()
    service = _service(tenant, owner, runner, _FakeStore(), settings=settings)
    for request in ("numpy", "fixture-package"):
        run = await _run(session, tenant, owner, chat, packages=(request,))
        assert await service.execute(session, run.id) is CodeRunStatus.DENIED
    assert not runner.executions

    run = await _run(session, tenant, owner, chat, packages=("pandas",))
    assert await service.execute(session, run.id) is CodeRunStatus.SUCCEEDED
    spec, execution = runner.executions[0]
    assert spec.profile == "hardened"
    assert execution.packages == ()
    events = await AuditEventRepository(session, tenant).list_recent(limit=20)
    started = next(event for event in events if event.action == "code_run.started")
    assert started.metadata["sandbox_profile"] == "hardened"
    assert started.metadata["sandbox_runtime"] == "runsc"
    assert started.metadata["image_digest"]


async def test_package_outside_the_image_and_allow_list_is_denied(
    session: AsyncSession,
) -> None:
    """The negative half of #504: a real install still needs a real grant.

    Admitting the baked stack must not turn into admitting everything — an unknown
    distribution is refused before any container command runs, and the refusal says
    what to change.
    """
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant, allowed=())
    runner, store = _FakeRunner(), _FakeStore()
    value = await _run(session, tenant, owner, chat, packages=("scikit-learn",))

    assert (
        await _service(tenant, owner, runner, store).execute(session, value.id)
        is CodeRunStatus.DENIED
    )
    assert runner.ensured == []
    persisted = await CodeRunRepository(session, tenant).get(value.id)
    assert persisted is not None
    assert "not installed in the code sandbox image" in persisted.stderr
    assert "allowed-packages" in persisted.stderr


async def test_denied_package_never_reaches_runner(session: AsyncSession) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant, allowed=("*",), denied=("requests",))
    runner, store = _FakeRunner(), _FakeStore()
    value = await _run(session, tenant, owner, chat, packages=("requests==2.32.3",))

    assert (
        await _service(tenant, owner, runner, store).execute(session, value.id)
        is CodeRunStatus.DENIED
    )
    assert runner.ensured == []
    assert runner.executions == []
    assert "code_run.denied" in await _actions(session, tenant)


async def test_runner_failure_is_terminal_not_stuck(session: AsyncSession) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    runner = _FakeRunner(raises=RuntimeError("boom"))
    value = await _run(session, tenant, owner, chat)

    status = await _service(tenant, owner, runner, _FakeStore()).execute(session, value.id)
    persisted = await CodeRunRepository(session, tenant).get(value.id)
    assert status is CodeRunStatus.FAILED
    assert persisted is not None and persisted.status is CodeRunStatus.FAILED


async def test_session_start_failure_is_terminal_not_stuck(session: AsyncSession) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    runner = _FakeRunner(ensure_raises=RuntimeError("runner unavailable"))
    value = await _run(session, tenant, owner, chat)

    status = await _service(tenant, owner, runner, _FakeStore()).execute(session, value.id)
    persisted = await CodeRunRepository(session, tenant).get(value.id)

    assert status is CodeRunStatus.FAILED
    assert persisted is not None and persisted.status is CodeRunStatus.FAILED
    sandbox = await SandboxSessionRepository(session, tenant).get_for_chat(chat)
    assert sandbox is not None and sandbox.status is SandboxSessionStatus.ERROR
    assert persisted.finished_at is not None


async def test_output_files_become_tenant_scoped_artifacts(session: AsyncSession) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    result = RunResult(
        status=CodeRunStatus.SUCCEEDED,
        exit_code=0,
        stdout="made it",
        stderr="",
        duration_ms=5,
        output_files=(OutputFile("report.csv", "text/csv", b"a,b\n1,2\n"),),
    )
    runner, store = _FakeRunner(result=result), _FakeStore()
    value = await _run(session, tenant, owner, chat)
    await _service(tenant, owner, runner, store).execute(session, value.id)

    persisted = await CodeRunRepository(session, tenant).get(value.id)
    assert persisted is not None and len(persisted.artifact_ids) == 1
    assert list(store.objects.values()) == [b"a,b\n1,2\n"]
    artifact = await ArtifactRepository(session, tenant).get(persisted.artifact_ids[0])
    assert artifact is not None
    assert artifact.id != persisted.id
    assert artifact.run_id is None
    assert getattr(artifact, "code_run_id", None) == persisted.id


async def test_only_valid_output_members_are_reported_and_capture_is_partial(
    session: AsyncSession,
) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    result = RunResult(
        status=CodeRunStatus.SUCCEEDED,
        exit_code=0,
        stdout="fixture completed",
        stderr="",
        duration_ms=5,
        output_files=(
            OutputFile("metadata.txt", "text/plain", b"valid"),
            OutputFile("nested/../invalid.txt", "text/plain", b"invalid"),
            OutputFile("forbidden.txt", "application/unsupported", b"invalid"),
        ),
    )
    store = _FakeStore()
    run = await _run(session, tenant, owner, chat)
    await _service(tenant, owner, _FakeRunner(result=result), store).execute(session, run.id)
    assert list(store.objects.values()) == [b"valid"]
    persisted = await CodeRunRepository(session, tenant).get(run.id)
    assert persisted is not None and len(persisted.artifact_ids) == 1
    assert getattr(persisted, "output_capture_status", None) == "partial"


async def test_duplicate_delivery_does_not_execute_twice(session: AsyncSession) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    runner, store = _FakeRunner(), _FakeStore()
    value = await _run(session, tenant, owner, chat)
    service = _service(tenant, owner, runner, store)

    await service.execute(session, value.id)
    await service.execute(session, value.id)
    assert len(runner.executions) == 1


async def test_cancel_winning_completion_race_keeps_killed_terminal_state(
    session: AsyncSession,
) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    value = await _run(session, tenant, owner, chat)

    class _CancelWinsRunner(_FakeRunner):
        async def execute(self, sandbox: SandboxSessionSpec, run: RunSpec) -> RunResult:
            await CodeRunRepository(session, tenant).mark_terminal(
                value.id,
                status=CodeRunStatus.KILLED,
                finished_at=datetime.now(UTC),
                stderr="Code execution was cancelled.",
            )
            return await super().execute(sandbox, run)

    runner = _CancelWinsRunner(
        result=RunResult(
            status=CodeRunStatus.SUCCEEDED,
            exit_code=0,
            stdout="done",
            stderr="",
            duration_ms=4,
            output_files=(OutputFile("late.txt", "text/plain", b"Late result"),),
        )
    )
    store = _FakeStore()
    status = await _service(tenant, owner, runner, store).execute(session, value.id)
    persisted = await CodeRunRepository(session, tenant).get(value.id)

    assert status is CodeRunStatus.KILLED
    assert persisted is not None
    assert persisted.status is CodeRunStatus.KILLED
    assert persisted.stderr == "Code execution was cancelled."
    assert not store.objects
    assert "artifact.created" not in await _actions(session, tenant)


async def test_cancel_before_running_transition_never_reaches_execution(
    session: AsyncSession,
) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    value = await _run(session, tenant, owner, chat)

    class _CancelDuringEnsureRunner(_FakeRunner):
        async def ensure_session(self, sandbox: SandboxSessionSpec) -> None:
            await super().ensure_session(sandbox)
            await CodeRunRepository(session, tenant).mark_terminal(
                value.id,
                status=CodeRunStatus.KILLED,
                finished_at=datetime.now(UTC),
                stderr="Code execution was cancelled.",
            )

    runner = _CancelDuringEnsureRunner()
    status = await _service(tenant, owner, runner, _FakeStore()).execute(session, value.id)

    assert status is CodeRunStatus.KILLED
    assert runner.executions == []


async def test_reset_and_close_drive_runner_and_audit(session: AsyncSession) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    runner = _FakeRunner()
    lifecycle = SandboxSessionService(
        session,
        tenant_id=tenant,
        owner_id=owner,
        runner=runner,
        settings=sandbox_settings(),
        denials=denial_context_from_session(
            session, tenant, owner, request_id="sandbox-request", source_ip="system"
        ),
    )
    first = await lifecycle.ensure(chat)
    second = await lifecycle.reset(chat)
    await lifecycle.close(chat)

    assert first.id == second.id
    assert second.generation == 2
    assert runner.resets[0][0].generation == 1
    assert runner.resets[0][1].generation == 2
    assert runner.closed[-1].generation == 2
    stored = await SandboxSessionRepository(session, tenant).get(first.id)
    assert stored is not None and stored.status is SandboxSessionStatus.CLOSED
    actions = await _actions(session, tenant)
    assert "sandbox_session.created" in actions
    assert "sandbox_session.reset" in actions
    assert "sandbox_session.closed" in actions


async def test_cancel_kills_run_and_advances_generation(session: AsyncSession) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    runner = _FakeRunner()
    lifecycle = SandboxSessionService(
        session,
        tenant_id=tenant,
        owner_id=owner,
        runner=runner,
        settings=sandbox_settings(),
        denials=denial_context_from_session(
            session, tenant, owner, request_id="sandbox-request", source_ip="system"
        ),
    )
    sandbox = await lifecycle.ensure(chat)
    value = await _run(session, tenant, owner, chat)
    await CodeRunRepository(session, tenant).mark_running(
        value.id,
        started_at=datetime.now(UTC),
        sandbox_session_id=sandbox.id,
        sandbox_generation=sandbox.generation,
    )

    cancelled = await lifecycle.cancel(value.id)
    advanced = await SandboxSessionRepository(session, tenant).get(sandbox.id)
    assert cancelled.status is CodeRunStatus.KILLED
    assert len(runner.cancelled) == 1
    assert runner.cancelled[0][0].sandbox_session_id == sandbox.id
    assert runner.cancelled[0][1] == value.id
    assert advanced is not None and advanced.generation == 2
    assert "code_run.cancelled" in await _actions(session, tenant)
    with pytest.raises(ConflictError):
        await lifecycle.cancel(value.id)


async def test_ensured_session_carries_the_configured_output_budget(
    session: AsyncSession,
) -> None:
    """``SANDBOX_OUTPUT_BYTES_CAP`` reaches the runner instead of being dropped.

    The runner reads a run's output directory into ITS OWN memory and is the single
    holder of the Docker socket, so an unbounded collection let one chat turn OOM the
    process every tenant's code execution depends on. The setting existed but nothing
    populated the spec field, so the number never left the backend.
    """
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    runner = _FakeRunner()
    settings = sandbox_settings(SANDBOX_OUTPUT_BYTES_CAP="2097152")
    lifecycle = SandboxSessionService(
        session,
        tenant_id=tenant,
        owner_id=owner,
        runner=runner,
        settings=settings,
        denials=denial_context_from_session(
            session, tenant, owner, request_id="sandbox-request", source_ip="system"
        ),
    )

    await lifecycle.ensure(chat)

    assert runner.ensured[0].output_bytes_cap == 2 * 1024 * 1024
    assert settings.sandbox_output_bytes_cap == 2 * 1024 * 1024


async def test_cancelling_old_run_does_not_destroy_or_advance_new_generation(
    session: AsyncSession,
) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    runner = _FakeRunner()
    lifecycle = SandboxSessionService(
        session,
        tenant_id=tenant,
        owner_id=owner,
        runner=runner,
        settings=sandbox_settings(),
        denials=denial_context_from_session(
            session, tenant, owner, request_id="sandbox-request", source_ip="system"
        ),
    )
    first = await lifecycle.ensure(chat)
    value = await _run(session, tenant, owner, chat)
    await CodeRunRepository(session, tenant).mark_running(
        value.id,
        started_at=datetime.now(UTC),
        sandbox_session_id=first.id,
        sandbox_generation=first.generation,
    )
    second = await lifecycle.reset(chat)

    cancelled = await lifecycle.cancel(value.id)
    current = await SandboxSessionRepository(session, tenant).get(first.id)

    assert cancelled.status is CodeRunStatus.KILLED
    assert runner.cancelled[-1][0].generation == 1
    assert current is not None
    assert current.generation == second.generation == 2


async def test_cross_tenant_and_non_owner_reads_are_404(session: AsyncSession) -> None:
    tenant_a, owner_a, chat_a = await _principal_chat(session)
    tenant_b, owner_b, _ = await _principal_chat(session, name="Globex", email="bob@globex.test")
    run = await _run(session, tenant_a, owner_a, chat_a)

    with pytest.raises(NotFoundError):
        await SandboxReadService(
            session,
            tenant_id=tenant_b,
            owner_id=owner_b,
            denials=denial_context_from_session(
                session, tenant_b, owner_b, request_id="sandbox-request", source_ip="system"
            ),
        ).get(run.id)

    other = await UserRepository(session, tenant_a).create(
        email="mallory@acme.test", password_hash="h", roles=[Role.MEMBER]
    )
    with pytest.raises(NotFoundError):
        await SandboxReadService(
            session,
            tenant_id=tenant_a,
            owner_id=other.id,
            denials=denial_context_from_session(
                session, tenant_a, other.id, request_id="sandbox-request", source_ip="system"
            ),
        ).get(run.id)


# --- #510: a lifecycle refusal must leave a trace ------------------------------


@pytest.mark.parametrize("lifecycle", ["ensure", "reset"])
async def test_a_disabled_lifecycle_refusal_is_audited(
    session: AsyncSession, lifecycle: str
) -> None:
    """INV-6: the 409 used to vanish without trace (spec 0004 §2.5).

    `_require_enabled` emitted a structlog line and nothing else — and spec 0004
    §2.4 puts ops telemetry explicitly OUTSIDE the product audit trail. Every
    neighbouring denial audits: the run path writes `code_run.denied` with its
    reason code, and the tool runner funnels all four refusal paths through
    `_finalise`. Lifecycle was the one hole, so "who tried to start a sandbox while
    execution was disabled, and when" was unanswerable from the trail.
    """
    tenant, owner, chat = await _principal_chat(session)
    # Deliberately NOT enabled — this is the refusal path.
    service = SandboxSessionService(
        session,
        tenant_id=tenant,
        owner_id=owner,
        runner=_FakeRunner(),
        settings=sandbox_settings(),
        denials=denial_context_from_session(
            session, tenant, owner, request_id="sandbox-request", source_ip="system"
        ),
    )

    with pytest.raises(SandboxDisabledError):
        await getattr(service, lifecycle)(chat)

    events = await AuditEventRepository(session, tenant).list_recent()
    denials = [e for e in events if e.action == "permission.denied"]
    assert denials, "a lifecycle refusal left no audit trace"
    denial = denials[0]
    assert denial.outcome.value == "denied"
    assert denial.resource_type == "sandbox_session"
    assert denial.resource_id == str(chat)
    assert denial.metadata["lifecycle"] == lifecycle
    # The reason code is what an operator surface reads to say WHY.
    assert denial.metadata["reason_code"]


async def test_closing_a_sandbox_is_allowed_even_when_execution_is_disabled(
    session: AsyncSession,
) -> None:
    """The deliberate asymmetry, pinned so nobody "fixes" it into a gate.

    `close` does not call `_require_enabled`, and must not: disabling code
    execution would otherwise strand every live container with no way to tear it
    down. Teardown is always permitted, and audits `sandbox_session.closed`.
    """
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    runner = _FakeRunner()
    service = SandboxSessionService(
        session,
        tenant_id=tenant,
        owner_id=owner,
        runner=runner,
        settings=sandbox_settings(),
        denials=denial_context_from_session(
            session, tenant, owner, request_id="sandbox-request", source_ip="system"
        ),
    )
    await service.ensure(chat)

    # Execution goes off AFTER the session exists.
    await TenantSandboxPolicyRepository(session, tenant).upsert(
        enabled=False,
        allowed_packages=(),
        denied_packages=(),
        egress_allowed=False,
        egress_allowlist=(),
        max_runtime_s=30,
        max_memory_mb=512,
        daily_runtime_cap_s=3600,
        max_concurrency=2,
        updated_by=None,
    )

    await service.close(chat)

    assert runner.closed, "teardown was refused, stranding the container"
    assert "sandbox_session.closed" in await _actions(session, tenant)


# --- #519 part 2: max_concurrency actually admits or refuses --------------------


async def test_max_concurrency_refuses_a_run_once_the_tenant_is_at_its_limit(
    session: AsyncSession,
) -> None:
    """The control was stored, clamped, returned by the admin API and rendered in the
    UI — and read by NO runtime path (#519).

    An operator watching concurrent runs overwhelm the runner would reach for exactly
    this setting, change it, and watch nothing happen. A limit that silently does
    nothing is worse than no limit: it consumes the attention that would otherwise go
    to finding a control that works.
    """
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)  # max_concurrency=2 in the helper's policy
    accounting = InMemorySandboxAccounting()
    service = _service(tenant, owner, _FakeRunner(), _FakeStore(), accounting)
    runs = CodeRunRepository(session, tenant)

    # Two runs already EXECUTING — each holds one of the tenant's
    # concurrency leases (#589 replaced the racy DB count with leases).
    for _ in range(2):
        occupied = await _run(session, tenant, owner, chat)
        await runs.mark_running(occupied.id, started_at=datetime.now(UTC))
        assert await accounting.acquire_lease(
            tenant, occupied.id, max_concurrency=2, ttl_seconds=600
        )
    await session.commit()

    third = await _run(session, tenant, owner, chat)
    status = await service.execute(session, third.id)

    assert status is CodeRunStatus.DENIED
    persisted = await runs.get(third.id)
    assert persisted is not None and persisted.status is CodeRunStatus.DENIED
    # The refusal names ITSELF, not a package or a disabled switch, so an operator is
    # not sent looking for a block that does not exist.
    events = await AuditEventRepository(session, tenant).list_recent(limit=20)
    denials = [e for e in events if e.metadata.get("reason_code") == "sandbox_concurrency_exceeded"]
    assert denials, "the concurrency refusal did not name itself in the audit trail"


async def test_a_queued_run_does_not_count_against_the_concurrency_limit(
    session: AsyncSession,
) -> None:
    """`QUEUED` holds no runner thread and no runner memory, so it must not count.

    Two reasons, and the second is the sharper one: a run is already `QUEUED` when its
    OWN admission check runs, so counting queued work would make the gate off by one
    and refuse the very first run on a limit of one. The first version of this fix did
    exactly that and turned an unrelated test red.
    """
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    service = _service(tenant, owner, _FakeRunner(), _FakeStore())

    # Three runs queued, none executing — well past `max_concurrency=2`.
    queued = [await _run(session, tenant, owner, chat) for _ in range(3)]
    await session.commit()

    assert await service.execute(session, queued[0].id) is CodeRunStatus.SUCCEEDED


# --- #509: the deny list reaches the resolver, and the manifest comes back ------


@pytest.mark.parametrize("denied", [("urllib3",), ("Urllib3<2",)])
async def test_the_tenant_deny_list_is_forwarded_to_the_runner(
    session: AsyncSession, denied: tuple[str, ...]
) -> None:
    """This layer only ever checked what the model ASKED for (#509).

    `pip install --find-links` takes the whole resolved wheelhouse, so a denied
    distribution can arrive as a dependency of an allowed one — deny `urllib3`, allow
    `requests`, ask for `requests`, get `urllib3` anyway. Only the runner sees the
    resolution, so it can only enforce a list it is actually given.
    """
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant, allowed=("requests",), denied=denied)
    runner = _FakeRunner()
    service = _service(tenant, owner, runner, _FakeStore())
    run = await _run(session, tenant, owner, chat, packages=("requests",))
    await session.commit()

    await service.execute(session, run.id)

    assert runner.executions, "the run never reached the runner"
    _, spec = runner.executions[-1]
    assert spec.denied_packages == ("urllib3",)


@pytest.mark.parametrize(
    ("legacy", "requested", "canonical_name"),
    [
        ("Urllib3<2", "urllib3==3", "urllib3"),
        ("Urllib_3<2", "urllib.3==3", "urllib-3"),
        ("Pandas<1", "pandas", "pandas"),
    ],
)
async def test_a_legacy_deny_requirement_blocks_the_whole_distribution(
    session: AsyncSession, legacy: str, requested: str, canonical_name: str
) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant, allowed=("*",), denied=(legacy,))
    runner = _FakeRunner()
    service = _service(tenant, owner, runner, _FakeStore())
    run = await _run(session, tenant, owner, chat, packages=(requested,))
    await session.commit()

    assert await service.execute(session, run.id) is CodeRunStatus.DENIED
    assert not runner.executions
    persisted = await CodeRunRepository(session, tenant).get(run.id)
    assert persisted is not None
    assert f"Package '{canonical_name}' is not allowed" in persisted.stderr


async def test_a_legacy_deny_entry_without_a_name_refuses_package_requests(
    session: AsyncSession,
) -> None:
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant, allowed=("*",), denied=("<2",))
    runner = _FakeRunner()
    service = _service(tenant, owner, runner, _FakeStore())
    with_packages = await _run(session, tenant, owner, chat, packages=("pandas",))
    without_packages = await _run(session, tenant, owner, chat)
    await session.commit()

    assert await service.execute(session, with_packages.id) is CodeRunStatus.DENIED
    assert not runner.executions
    assert await service.execute(session, without_packages.id) is CodeRunStatus.SUCCEEDED
    assert runner.executions[0][1].denied_packages == ()


async def test_a_legacy_deny_list_row_never_makes_every_run_fail(
    session: AsyncSession,
) -> None:
    """#565: a row stored before the admin write was validated must not 422 every run.

    The runner refuses the whole execute request if ANY deny entry is blank, longer
    than 300 characters, or the 201st — and the list is sent on every request, even
    one that installs nothing. The seam forwards only what the runner can accept.
    """
    tenant, owner, chat = await _principal_chat(session)
    legacy = ("urllib3", "   ", "", "x" * 301, *(f"pkg{i}" for i in range(205)))
    await _enable(session, tenant, denied=legacy)
    runner = _FakeRunner()
    service = _service(tenant, owner, runner, _FakeStore())
    run = await _run(session, tenant, owner, chat)
    await session.commit()

    assert await service.execute(session, run.id) is CodeRunStatus.SUCCEEDED

    _, spec = runner.executions[-1]
    assert spec.denied_packages[0] == "urllib3"
    assert len(spec.denied_packages) <= 200
    assert all(0 < len(value.strip()) <= 300 for value in spec.denied_packages)


async def test_an_install_under_a_truncated_deny_list_fails_closed(
    session: AsyncSession,
) -> None:
    """The control for the test above: robustness must not WEAKEN the deny list.

    A run that installs packages relies on the runner checking the RESOLVED tree
    against the WHOLE list (#509). If any real entry had to be skipped, that check
    would be incomplete, so the install is refused — with a message naming the
    policy — rather than run against a silently shortened list.
    """
    tenant, owner, chat = await _principal_chat(session)
    legacy = tuple(f"pkg{i}" for i in range(201))
    await _enable(session, tenant, allowed=("requests",), denied=legacy)
    runner = _FakeRunner()
    service = _service(tenant, owner, runner, _FakeStore())
    run = await _run(session, tenant, owner, chat, packages=("requests",))
    await session.commit()

    assert await service.execute(session, run.id) is CodeRunStatus.DENIED

    assert runner.executions == []
    persisted = await CodeRunRepository(session, tenant).get(run.id)
    assert persisted is not None
    assert "deny list" in persisted.stderr


async def test_the_install_manifest_is_persisted_on_the_run(session: AsyncSession) -> None:
    """`requested_packages` recorded one name for a whole dependency tree (#509).

    Without the resolved set an operator cannot answer "did any run install the
    distribution that was later found to be malicious?" — the audit row named only the
    top-level request.
    """
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant, allowed=("requests",))
    manifest = (
        {"name": "requests", "version": "2.32.3", "sha256": "a" * 64},
        {"name": "urllib3", "version": "2.2.2", "sha256": "b" * 64},
    )
    runner = _FakeRunner(
        result=RunResult(
            status=CodeRunStatus.SUCCEEDED,
            exit_code=0,
            stdout="ok",
            stderr="",
            duration_ms=5,
            image_digest="python@sha256:runtime",
            resolved_packages=manifest,
            resource_usage=ResourceUsage(output_bytes=1),
        )
    )
    service = _service(tenant, owner, runner, _FakeStore())
    run = await _run(session, tenant, owner, chat, packages=("requests",))
    await session.commit()

    await service.execute(session, run.id)

    persisted = await CodeRunRepository(session, tenant).get(run.id)
    assert persisted is not None
    assert persisted.resolved_packages is not None
    names = {entry["name"] for entry in persisted.resolved_packages}
    # The transitive dependency the request never mentioned is on the record.
    assert names == {"requests", "urllib3"}
    assert persisted.requested_packages == ("requests",)


async def test_a_run_that_reported_no_manifest_records_null_not_empty(
    session: AsyncSession,
) -> None:
    """ "We did not learn what this installed" is a different fact from "nothing".

    Writing `[]` unconditionally would put a false statement in the record that exists
    to answer exactly that question — and every row predating the column would claim
    to have installed nothing.
    """
    tenant, owner, chat = await _principal_chat(session)
    await _enable(session, tenant)
    service = _service(tenant, owner, _FakeRunner(), _FakeStore())
    run = await _run(session, tenant, owner, chat)
    await session.commit()

    await service.execute(session, run.id)

    persisted = await CodeRunRepository(session, tenant).get(run.id)
    assert persisted is not None
    assert persisted.resolved_packages is None
