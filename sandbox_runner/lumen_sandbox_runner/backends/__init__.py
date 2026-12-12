"""Sandbox runner execution backends and factory selection (ADR-0038, Issue #1066)."""

from __future__ import annotations

import os
from typing import Protocol
from uuid import UUID

from lumen_sandbox_runner.backends.fencing import (
    ALLOWED_CANCELLATION_TRANSITIONS,
    CancellationState,
    ExecutionLease,
    FenceError,
    InMemoryLeaseStore,
    InvalidCancellationTransitionError,
    LeaseHeldError,
    LeaseKey,
    LeaseStore,
    SessionKilledError,
    StaleFenceError,
)
from lumen_sandbox_runner.backends.kubernetes import (
    APPROVED_RUNTIME_CLASSES,
    FORBIDDEN_RUNTIME_HANDLERS,
    PROVIDER_CAPABILITY_MATRIX,
    InClusterKubernetesClient,
    KubernetesApiClient,
    KubernetesApiError,
    KubernetesConfig,
    KubernetesSandboxEngine,
    PodExecResult,
    build_sandbox_pod_spec,
    make_sandbox_pod_name,
    verify_admitted_pod,
)
from lumen_sandbox_runner.binary import Transfer
from lumen_sandbox_runner.engine import DockerSandboxEngine, RunnerError
from lumen_sandbox_runner.models import EnsureSessionRequest, ExecuteRequest

BACKEND_ENV = "SANDBOX_BACKEND"
SUPPORTED_BACKENDS: frozenset[str] = frozenset({"docker", "kubernetes"})


class SandboxEngine(Protocol):
    """Common engine boundary served by ``lumen_sandbox_runner.main``."""

    def ready(self) -> dict[str, object]: ...

    def list_profiles(self) -> dict[str, object]: ...

    def recover_hardened_sessions(self) -> int: ...

    def ensure(self, session_id: UUID, request: EnsureSessionRequest) -> dict[str, object]: ...

    def inspect(self, session_id: UUID) -> dict[str, object]: ...

    def execute_existing(
        self,
        session_id: UUID,
        request: ExecuteRequest,
        transfer: Transfer | None = None,
    ) -> dict[str, object]: ...

    def close(self, session_id: UUID, generation: int | None = None) -> None: ...

    def cancel(self, session_id: UUID, generation: int, execution_id: UUID) -> object: ...


def configured_backend() -> str:
    """Return the configured runner backend name, failing closed on unknown values."""
    raw = os.environ.get(BACKEND_ENV, "docker").strip().lower()
    if raw not in SUPPORTED_BACKENDS:
        raise RunnerError(
            f"unsupported {BACKEND_ENV} value {raw!r}; "
            f"expected one of {sorted(SUPPORTED_BACKENDS)}",
            status_code=500,
        )
    return raw


def create_engine(backend: str | None = None) -> DockerSandboxEngine | KubernetesSandboxEngine:
    """Instantiate the configured sandbox execution backend."""
    selected = configured_backend() if backend is None else backend.strip().lower()
    if selected == "docker":
        return DockerSandboxEngine()
    if selected == "kubernetes":
        return KubernetesSandboxEngine.from_env()
    raise RunnerError(
        f"unsupported sandbox backend {selected!r}; expected one of {sorted(SUPPORTED_BACKENDS)}",
        status_code=500,
    )


__all__ = [
    "ALLOWED_CANCELLATION_TRANSITIONS",
    "APPROVED_RUNTIME_CLASSES",
    "BACKEND_ENV",
    "FORBIDDEN_RUNTIME_HANDLERS",
    "PROVIDER_CAPABILITY_MATRIX",
    "SUPPORTED_BACKENDS",
    "CancellationState",
    "ExecutionLease",
    "FenceError",
    "InClusterKubernetesClient",
    "InMemoryLeaseStore",
    "InvalidCancellationTransitionError",
    "KubernetesApiClient",
    "KubernetesApiError",
    "KubernetesConfig",
    "KubernetesSandboxEngine",
    "LeaseHeldError",
    "LeaseKey",
    "LeaseStore",
    "PodExecResult",
    "SandboxEngine",
    "SessionKilledError",
    "StaleFenceError",
    "build_sandbox_pod_spec",
    "configured_backend",
    "create_engine",
    "make_sandbox_pod_name",
    "verify_admitted_pod",
]
