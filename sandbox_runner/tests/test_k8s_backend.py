"""Offline tests for the Kubernetes-native sandbox runner backend (Issue #1066, ADR-0038)."""

from __future__ import annotations

import copy
import hashlib
import io
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from lumen_sandbox_runner import auth, main
from lumen_sandbox_runner.backends import (
    BACKEND_ENV,
    PROVIDER_CAPABILITY_MATRIX,
    CancellationState,
    InMemoryLeaseStore,
    InvalidCancellationTransitionError,
    KubernetesApiError,
    KubernetesConfig,
    KubernetesSandboxEngine,
    LeaseHeldError,
    PodExecResult,
    SessionKilledError,
    StaleFenceError,
    build_sandbox_pod_spec,
    configured_backend,
    create_engine,
    make_sandbox_pod_name,
    verify_admitted_pod,
)
from lumen_sandbox_runner.binary import InputFile, InputManifest, Transfer
from lumen_sandbox_runner.engine import RunnerError
from lumen_sandbox_runner.models import ContainerPolicy, EnsureSessionRequest, ExecuteRequest
from lumen_sandbox_runner.profiles import RuntimeProfileRegistry

PINNED_IMAGE = "registry.example.invalid/lumen/sandbox-exec-analytics@sha256:" + "a" * 64
ALT_PINNED_IMAGE = "registry.example.invalid/lumen/sandbox-exec-base@sha256:" + "b" * 64


class FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeKubernetesApiClient:
    """In-memory mock Kubernetes API server enforcing UID preconditions and admission hooks."""

    def __init__(
        self,
        *,
        runtime_classes: dict[str, dict[str, Any]] | None = None,
        admission_mutator: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        exec_handler: Callable[[str, str, list[str], bytes | None, float | None], PodExecResult]
        | None = None,
    ) -> None:
        self.runtime_classes: dict[str, dict[str, Any]] = (
            {
                "gvisor": {
                    "apiVersion": "node.k8s.io/v1",
                    "kind": "RuntimeClass",
                    "handler": "gvisor",
                },
                "kata": {"apiVersion": "node.k8s.io/v1", "kind": "RuntimeClass", "handler": "kata"},
            }
            if runtime_classes is None
            else dict(runtime_classes)
        )
        self.pods: dict[tuple[str, str], dict[str, Any]] = {}
        self.created_manifests: list[dict[str, Any]] = []
        self.deleted_calls: list[tuple[str, str, str | None]] = []
        self.exec_calls: list[tuple[str, str, list[str], bytes | None]] = []
        self.admission_mutator = admission_mutator
        self.exec_handler = exec_handler
        self.fail_delete_with: KubernetesApiError | None = None
        self.fail_get_after_delete_phase: str | None = None
        self._uid_seq = 0

    def get_runtime_class(self, name: str) -> dict[str, Any]:
        rc = self.runtime_classes.get(name)
        if rc is None:
            raise KubernetesApiError(
                f"runtimeclasses.node.k8s.io {name!r} not found",
                status_code=404,
                reason="NotFound",
            )
        return copy.deepcopy(rc)

    def create_pod(self, namespace: str, pod_manifest: dict[str, Any]) -> dict[str, Any]:
        self.created_manifests.append(copy.deepcopy(pod_manifest))
        pod = copy.deepcopy(pod_manifest)
        name = pod["metadata"]["name"]
        if (namespace, name) in self.pods:
            raise KubernetesApiError(
                f"pods {name!r} already exists", status_code=409, reason="AlreadyExists"
            )
        self._uid_seq += 1
        pod["metadata"]["uid"] = f"pod-uid-{self._uid_seq}"
        pod["metadata"]["namespace"] = namespace
        pod["status"] = {"phase": "Running"}
        if self.admission_mutator is not None:
            pod = self.admission_mutator(pod)
        self.pods[(namespace, name)] = pod
        return copy.deepcopy(pod)

    def get_pod(self, namespace: str, name: str) -> dict[str, Any]:
        pod = self.pods.get((namespace, name))
        if pod is None:
            raise KubernetesApiError(f"pods {name!r} not found", status_code=404, reason="NotFound")
        return copy.deepcopy(pod)

    def list_pods(self, namespace: str, *, label_selector: str) -> list[dict[str, Any]]:
        requirements = [
            part.split("=", 1) for part in label_selector.split(",") if "=" in part
        ]
        matched: list[dict[str, Any]] = []
        for (ns, _name), pod in self.pods.items():
            if ns != namespace:
                continue
            labels = (pod.get("metadata") or {}).get("labels") or {}
            if all(labels.get(k) == v for k, v in requirements):
                matched.append(copy.deepcopy(pod))
        return matched

    def delete_pod(
        self,
        namespace: str,
        name: str,
        *,
        uid: str | None = None,
        grace_period_seconds: int = 0,
    ) -> None:
        del grace_period_seconds
        self.deleted_calls.append((namespace, name, uid))
        if self.fail_delete_with is not None:
            raise self.fail_delete_with
        pod = self.pods.get((namespace, name))
        if pod is None:
            raise KubernetesApiError(f"pods {name!r} not found", status_code=404, reason="NotFound")
        current_uid = (pod.get("metadata") or {}).get("uid")
        if uid is not None and current_uid != uid:
            raise KubernetesApiError(
                f"UID precondition failed: expected {uid!r}, actual {current_uid!r}",
                status_code=412,
                reason="PreconditionFailed",
            )
        if self.fail_get_after_delete_phase is not None:
            pod["status"] = {"phase": self.fail_get_after_delete_phase}
            return
        del self.pods[(namespace, name)]

    def exec_in_pod(
        self,
        namespace: str,
        name: str,
        *,
        container: str,
        command: list[str],
        stdin_data: bytes | None = None,
        timeout_seconds: float | None = None,
    ) -> PodExecResult:
        if (namespace, name) not in self.pods:
            raise KubernetesApiError(f"pods {name!r} not found", status_code=404, reason="NotFound")
        self.exec_calls.append((name, container, list(command), stdin_data))
        if self.exec_handler is not None:
            return self.exec_handler(name, container, command, stdin_data, timeout_seconds)
        return PodExecResult(exit_code=0, stdout="ok\n", stderr="")

    def get_pod_logs(
        self,
        namespace: str,
        name: str,
        *,
        container: str,
        limit_bytes: int | None = None,
    ) -> str:
        del container, limit_bytes
        if (namespace, name) not in self.pods:
            raise KubernetesApiError(f"pods {name!r} not found", status_code=404, reason="NotFound")
        return "ok\n"


def _make_config(**overrides: Any) -> KubernetesConfig:
    defaults: dict[str, Any] = {
        "namespace": "lumen-sandboxes",
        "runtime_class_name": "gvisor",
        "provider": "gke",
        "image": PINNED_IMAGE,
        "runtime_profile": "python-data-science",
        "lease_ttl_seconds": 30.0,
        "profile_images": {
            "python-data-science": PINNED_IMAGE,
            "base": ALT_PINNED_IMAGE,
        },
    }
    defaults.update(overrides)
    return KubernetesConfig(**defaults)


def _exec_request(**overrides: Any) -> ExecuteRequest:
    payload: dict[str, Any] = {
        "generation": 1,
        "profile": "hardened",
        "runtime_profile": "python-data-science",
        "analytical": True,
        "execution_id": uuid4(),
        "code": "print('hello from k8s sandbox')",
        "wall_clock_seconds": 15,
        "container": {
            "runtime": "runsc",
            "cpus": 0.5,
            "memory_bytes": 256 * 1024 * 1024,
            "scratch_bytes": 128 * 1024 * 1024,
            "wall_clock_seconds": 15,
            "output_bytes_cap": 1024 * 1024,
        },
    }
    payload.update(overrides)
    return ExecuteRequest.model_validate(payload)


def _ensure_request(**overrides: Any) -> EnsureSessionRequest:
    payload: dict[str, Any] = {
        "generation": 1,
        "profile": "hardened",
        "runtime_profile": "python-data-science",
        "image": PINNED_IMAGE,
        "container": {
            "runtime": "runsc",
            "cpus": 0.5,
            "memory_bytes": 256 * 1024 * 1024,
            "scratch_bytes": 128 * 1024 * 1024,
            "wall_clock_seconds": 15,
            "output_bytes_cap": 1024 * 1024,
        },
    }
    payload.update(overrides)
    return EnsureSessionRequest.model_validate(payload)


# --- 1. Pod spec hardening & RuntimeClass tests ------------------------------


@pytest.mark.parametrize("runtime_class", ["gvisor", "kata"])
def test_pod_spec_enforces_all_hardening_invariants(runtime_class: str) -> None:
    registry = RuntimeProfileRegistry.load()
    manifest = registry.resolve("python-data-science")
    config = _make_config(
        runtime_class_name=runtime_class,
        provider="gke" if runtime_class == "gvisor" else "aks",
    )
    session_id = uuid4()
    execution_id = uuid4()
    pod_name = make_sandbox_pod_name(session_id, 1, execution_id, 3)

    pod = build_sandbox_pod_spec(
        config=config,
        pod_name=pod_name,
        session_id=session_id,
        generation=1,
        execution_id=execution_id,
        fence_token=3,
        owner_id="runner-1",
        image=PINNED_IMAGE,
        runtime_profile=manifest,
        policy=ContainerPolicy(
            cpus=10.0,  # exceeds max_cpus=2.0 -> must clamp
            memory_bytes=10 * 1024 * 1024 * 1024,  # exceeds max_memory -> must clamp
            scratch_bytes=10 * 1024 * 1024 * 1024,  # exceeds max_ephemeral -> must clamp
            wall_clock_seconds=9999,  # exceeds max_wall_clock=300 -> must clamp
        ),
        has_staged_inputs=True,
    )

    assert pod["apiVersion"] == "v1"
    assert pod["kind"] == "Pod"
    assert pod["metadata"]["namespace"] == "lumen-sandboxes"
    assert pod["metadata"]["labels"]["lumen.dev/sandbox-managed"] == "true"
    assert pod["metadata"]["labels"]["lumen.dev/fence-token"] == "3"
    assert pod["metadata"]["labels"]["lumen.dev/runtime-profile"] == "python-data-science"
    assert (
        pod["metadata"]["annotations"]["lumen.dev/runtime-profile-sha256"]
        == manifest.manifest_sha256
    )

    spec = pod["spec"]
    assert spec["runtimeClassName"] == runtime_class
    assert spec["restartPolicy"] == "Never"
    assert spec["automountServiceAccountToken"] is False
    assert spec["enableServiceLinks"] is False
    assert spec["hostNetwork"] is False
    assert spec["hostPID"] is False
    assert spec["hostIPC"] is False
    assert spec["shareProcessNamespace"] is False
    assert spec["activeDeadlineSeconds"] == 300  # clamped to max_wall_clock_seconds

    pod_sc = spec["securityContext"]
    assert pod_sc["runAsNonRoot"] is True
    assert pod_sc["runAsUser"] == 1000
    assert pod_sc["runAsGroup"] == 1000
    assert pod_sc["fsGroup"] == 1000
    assert pod_sc["seccompProfile"] == {"type": "RuntimeDefault"}

    # Required node affinity + taint tolerations (tolerations alone never suffice)
    terms = spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][
        "nodeSelectorTerms"
    ]
    expr_map = {e["key"]: e["values"] for e in terms[0]["matchExpressions"]}
    assert expr_map["kubernetes.io/os"] == ["linux"]
    assert expr_map["lumen.dev/sandbox-pool"] == ["true"]
    assert any(
        t["key"] == "lumen.dev/workload" and t["value"] == "sandbox" and t["effect"] == "NoSchedule"
        for t in spec["tolerations"]
    )

    # Every container + initContainer enforces Pod Security Restricted invariants
    all_containers = spec["containers"] + spec["initContainers"]
    assert len(all_containers) == 2
    for container in all_containers:
        assert container["image"] == PINNED_IMAGE
        csc = container["securityContext"]
        assert csc["allowPrivilegeEscalation"] is False
        assert csc["readOnlyRootFilesystem"] is True
        assert csc["runAsNonRoot"] is True
        assert csc["runAsUser"] == 1000
        assert csc["privileged"] is False
        assert csc["capabilities"] == {"drop": ["ALL"]}
        assert csc["seccompProfile"] == {"type": "RuntimeDefault"}
        limits = container["resources"]["limits"]
        assert set(limits) >= {"cpu", "memory", "ephemeral-storage"}
        # Zero secrets/credentials in env
        for env_entry in container["env"]:
            assert "valueFrom" not in env_entry
            assert "SECRET" not in env_entry["name"]
            assert "PASSWORD" not in env_entry["name"]
            assert "TOKEN" not in env_entry["name"]

    # Main container resource clamping and read-only input mount
    main_container = spec["containers"][0]
    assert main_container["resources"]["limits"]["cpu"] == "2000m"
    assert main_container["resources"]["limits"]["memory"] == "2048Mi"
    assert main_container["resources"]["limits"]["ephemeral-storage"] == "1024Mi"
    inputs_mount = next(
        m for m in main_container["volumeMounts"] if m["mountPath"] == "/workspace/inputs"
    )
    assert inputs_mount["readOnly"] is True

    # Volumes must be strictly sized emptyDir (no hostPath, secret, projected, configMap)
    for vol in spec["volumes"]:
        assert set(vol) == {"name", "emptyDir"}
        assert vol["emptyDir"]["sizeLimit"]


# --- 2. Fail-closed RuntimeClass & config validation (AC-N) ------------------


@pytest.mark.parametrize("bad_runtime", ["", "runc", "crun", "default", "docker", "untrusted"])
def test_config_rejects_runc_or_unapproved_runtime_class(bad_runtime: str) -> None:
    with pytest.raises(RunnerError, match="RuntimeClass"):
        _make_config(runtime_class_name=bad_runtime)


@pytest.mark.parametrize(
    "bad_image",
    [
        "",
        "python:3.12-slim",
        "registry.example.invalid/lumen/sandbox:latest",
        "registry.example.invalid/lumen/sandbox@sha256:short",
    ],
)
def test_config_rejects_unpinned_or_latest_image(bad_image: str) -> None:
    with pytest.raises(RunnerError, match="digest-pinned"):
        _make_config(image=bad_image)


@pytest.mark.parametrize("bad_ns", ["", "default", "kube-system", "kube-public", "Invalid_NS"])
def test_config_rejects_system_or_invalid_namespace(bad_ns: str) -> None:
    with pytest.raises(RunnerError, match="namespace"):
        _make_config(namespace=bad_ns)


def test_config_rejects_root_uid() -> None:
    with pytest.raises(RunnerError, match="non-root"):
        _make_config(pod_uid_user=0)


def test_missing_runtime_class_fails_closed_never_falls_back_to_runc() -> None:
    client = FakeKubernetesApiClient(runtime_classes={})
    engine = KubernetesSandboxEngine(config=_make_config(), k8s_client=client)

    with pytest.raises(RunnerError, match="refusing fallback to runc") as ready_err:
        engine.ready()
    assert ready_err.value.status_code == 503

    with pytest.raises(RunnerError, match="refusing fallback to runc") as startup_err:
        engine.recover_hardened_sessions()
    assert startup_err.value.status_code == 503

    with pytest.raises(RunnerError, match="refusing fallback to runc") as exec_err:
        engine.execute_existing(uuid4(), _exec_request())
    assert exec_err.value.status_code == 503
    assert client.created_manifests == []


def test_runtime_class_backed_by_runc_handler_fails_closed() -> None:
    client = FakeKubernetesApiClient(
        runtime_classes={"gvisor": {"handler": "runc"}}
    )
    engine = KubernetesSandboxEngine(config=_make_config(), k8s_client=client)

    with pytest.raises(RunnerError, match="unsupported handler") as err:
        engine.ready()
    assert err.value.status_code == 503


# --- 3. Admission read-back verification (ADR-0038 §2) -----------------------


@pytest.mark.parametrize(
    "mutation_name,mutator,expected_match",
    [
        (
            "stripped-runtime-class",
            lambda p: (p["spec"].pop("runtimeClassName"), p)[1],
            "runtimeClassName mismatch",
        ),
        (
            "downgraded-to-runc",
            lambda p: (p["spec"].__setitem__("runtimeClassName", "runc"), p)[1],
            "runtimeClassName mismatch",
        ),
        (
            "automount-sa-token-enabled",
            lambda p: (p["spec"].__setitem__("automountServiceAccountToken", True), p)[1],
            "automountServiceAccountToken",
        ),
        (
            "writable-rootfs",
            lambda p: (
                p["spec"]["containers"][0]["securityContext"].__setitem__(
                    "readOnlyRootFilesystem", False
                ),
                p,
            )[1],
            "readOnlyRootFilesystem",
        ),
        (
            "injected-secret-volume",
            lambda p: (
                p["spec"]["volumes"].append({"name": "stolen", "secret": {"secretName": "db"}}),
                p,
            )[1],
            "forbidden volume source",
        ),
        (
            "injected-hostpath-volume",
            lambda p: (
                p["spec"]["volumes"].append({"name": "sock", "hostPath": {"path": "/var/run"}}),
                p,
            )[1],
            "forbidden volume source",
        ),
        (
            "altered-image",
            lambda p: (p["spec"]["containers"][0].__setitem__("image", "evil:latest"), p)[1],
            "image mismatch",
        ),
        (
            "writable-inputs-mount",
            lambda p: (
                next(
                    m
                    for m in p["spec"]["containers"][0]["volumeMounts"]
                    if m["mountPath"] == "/workspace/inputs"
                ).__setitem__("readOnly", False),
                p,
            )[1],
            "mount /workspace/inputs read-only",
        ),
    ],
)
def test_admission_readback_rejects_mutated_pod_and_deletes_pinned_by_uid(
    mutation_name: str,
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
    expected_match: str,
) -> None:
    del mutation_name
    client = FakeKubernetesApiClient(admission_mutator=mutator)
    engine = KubernetesSandboxEngine(config=_make_config(), k8s_client=client)

    with pytest.raises(RunnerError, match=expected_match) as err:
        engine.execute_existing(uuid4(), _exec_request())

    assert err.value.status_code == 503
    # No code ever ran in the mutated Pod, and the Pod was immediately deleted pinned by UID!
    assert client.exec_calls == []
    assert client.pods == {}
    assert len(client.deleted_calls) == 1
    assert client.deleted_calls[0][2] == "pod-uid-1"


def test_verify_admitted_pod_rejects_missing_uid() -> None:
    registry = RuntimeProfileRegistry.load()
    config = _make_config()
    pod = build_sandbox_pod_spec(
        config=config,
        pod_name="lumen-sbx-test-g1-abc-f1",
        session_id=uuid4(),
        generation=1,
        execution_id=uuid4(),
        fence_token=1,
        owner_id="runner-1",
        image=PINNED_IMAGE,
        runtime_profile=registry.resolve("python-data-science"),
    )
    with pytest.raises(RunnerError, match="metadata.uid"):
        verify_admitted_pod(pod, config=config, expected_image=PINNED_IMAGE)


# --- 4. Runtime profile integration (PR #1215) -------------------------------


def test_runtime_profile_manifest_verified_and_recorded_in_execution_result() -> None:
    client = FakeKubernetesApiClient()
    engine = KubernetesSandboxEngine(config=_make_config(), k8s_client=client)
    session_id = uuid4()

    ensured = engine.ensure(session_id, _ensure_request(runtime_profile="analytics"))
    assert ensured["runtime_profile"] == "python-data-science"
    assert len(str(ensured["runtime_profile_manifest_sha256"])) == 64

    result = engine.execute_existing(session_id, _exec_request(runtime_profile="analytics"))
    assert result["status"] == "succeeded"
    assert result["runtime_class"] == "gvisor"
    assert result["runtime_profile"] == "python-data-science"
    assert result["runtime_profile_manifest_sha256"] == ensured["runtime_profile_manifest_sha256"]
    assert result["image_digest"] == "sha256:" + "a" * 64
    assert result["fence_token"] == 1
    assert result["pod_uid"] == "pod-uid-1"
    resolved_names = {entry["name"] for entry in result["resolved_packages"]}
    assert {"numpy", "pandas", "pyarrow", "duckdb", "polars", "scipy"} <= resolved_names
    # Ephemeral Pod cleaned up after completion
    assert client.pods == {}


def test_unknown_profile_and_runtime_installs_in_analytical_profile_fail_closed() -> None:
    client = FakeKubernetesApiClient()
    engine = KubernetesSandboxEngine(config=_make_config(), k8s_client=client)

    with pytest.raises(RunnerError, match="unknown") as unknown_err:
        engine.execute_existing(uuid4(), _exec_request(runtime_profile="nonexistent"))
    assert unknown_err.value.status_code == 422

    with pytest.raises(RunnerError, match="does not permit runtime package") as install_err:
        engine.execute_existing(uuid4(), _exec_request(packages=["requests"]))
    assert install_err.value.status_code == 422
    assert client.created_manifests == []


def test_ensure_rejects_compatibility_profile_and_unapproved_image() -> None:
    client = FakeKubernetesApiClient()
    engine = KubernetesSandboxEngine(config=_make_config(), k8s_client=client)

    with pytest.raises(RunnerError, match="hardened") as compat_err:
        engine.ensure(uuid4(), _ensure_request(profile="compatibility"))
    assert compat_err.value.status_code == 422

    with pytest.raises(RunnerError, match="pinned profile image") as img_err:
        engine.ensure(uuid4(), _ensure_request(image="evil/image@sha256:" + "f" * 64))
    assert img_err.value.status_code == 409


# --- 5. Distributed fencing, monotonic tokens & split-brain rejection --------


def test_distributed_fencing_monotonic_tokens_and_stale_worker_rejection() -> None:
    clock = FakeClock(1000.0)
    store = InMemoryLeaseStore(clock=clock)
    session_id = uuid4()
    execution_id = uuid4()

    lease1 = store.acquire(
        session_id,
        1,
        execution_id,
        owner_id="runner-a",
        pod_name_factory=lambda f: make_sandbox_pod_name(session_id, 1, execution_id, f),
        ttl_seconds=10.0,
    )
    assert lease1.fence_token == 1

    # Concurrent Worker B is rejected while Worker A's lease is active.
    with pytest.raises(LeaseHeldError):
        store.acquire(
            session_id,
            1,
            execution_id,
            owner_id="runner-b",
            pod_name_factory=lambda f: make_sandbox_pod_name(session_id, 1, execution_id, f),
            ttl_seconds=10.0,
        )

    # Advance past lease expiry -> Worker B acquires strictly higher monotonic fence token (2).
    clock.advance(11.0)
    lease2 = store.acquire(
        session_id,
        1,
        execution_id,
        owner_id="runner-b",
        pod_name_factory=lambda f: make_sandbox_pod_name(session_id, 1, execution_id, f),
        ttl_seconds=10.0,
    )
    assert lease2.fence_token == 2
    assert lease2.pod_name != lease1.pod_name

    # Stale Worker A CANNOT bind Pod UID, renew, assert fence, or publish results!
    with pytest.raises(StaleFenceError):
        store.bind_pod_uid(lease1, "pod-uid-old")
    with pytest.raises(StaleFenceError):
        store.renew(lease1, 10.0)
    with pytest.raises(StaleFenceError):
        store.assert_active_fence(lease1)
    with pytest.raises(StaleFenceError):
        store.publish_result(lease1, {"status": "succeeded", "output_files": [{"filename": "bad"}]})

    # Worker B (current fence=2) succeeds.
    bound = store.bind_pod_uid(lease2, "pod-uid-new")
    published = store.publish_result(bound, {"status": "succeeded", "fence_token": 2})
    assert published.result_published is True
    assert store.get_published_result(session_id, 1, execution_id)["fence_token"] == 2


def test_split_brain_stale_runner_cannot_write_artifacts_after_lease_expiry_and_cancel() -> None:
    clock = FakeClock(2000.0)
    store = InMemoryLeaseStore(clock=clock)
    session_id = uuid4()
    execution_id = uuid4()

    # Worker B will adopt and cancel the execution mid-flight while Worker A is executing.
    engine_b_holder: list[KubernetesSandboxEngine] = []

    def simulate_split_brain(
        pod_name: str,
        container: str,
        command: list[str],
        stdin_data: bytes | None,
        timeout_seconds: float | None,
    ) -> PodExecResult:
        del pod_name, container, command, stdin_data, timeout_seconds
        # Worker A stalls beyond its lease TTL; Worker B cancels and cleans up!
        clock.advance(35.0)
        cancel_res = engine_b_holder[0].cancel(session_id, 1, execution_id)
        assert cancel_res["state"] == str(CancellationState.CLEANUP_CONFIRMED)
        assert cancel_res["fence_token"] == 2
        # Worker A wakes up and tries to return an artifact.
        return PodExecResult(
            exit_code=0,
            stdout="stale output",
            output_files=({"filename": "leak.csv", "data": b"secret,data"},),
        )

    client = FakeKubernetesApiClient(exec_handler=simulate_split_brain)
    engine_a = KubernetesSandboxEngine(
        config=_make_config(lease_ttl_seconds=30.0),
        k8s_client=client,
        lease_store=store,
        owner_id="runner-a",
    )
    engine_b = KubernetesSandboxEngine(
        config=_make_config(lease_ttl_seconds=30.0),
        k8s_client=client,
        lease_store=store,
        owner_id="runner-b",
    )
    engine_b_holder.append(engine_b)

    transfer = Transfer()
    with pytest.raises(RunnerError, match="stale fencing token") as err:
        engine_a.execute_existing(
            session_id, _exec_request(execution_id=execution_id), transfer=transfer
        )

    assert err.value.status_code == 409
    # Stale runner wrote ZERO artifacts and published ZERO results!
    assert transfer.outputs == []
    assert store.get_published_result(session_id, 1, execution_id) is None


def test_stale_runner_cannot_resume_killed_session() -> None:
    store = InMemoryLeaseStore()
    client = FakeKubernetesApiClient()
    engine_a = KubernetesSandboxEngine(
        config=_make_config(), k8s_client=client, lease_store=store, owner_id="runner-a"
    )
    engine_b = KubernetesSandboxEngine(
        config=_make_config(), k8s_client=client, lease_store=store, owner_id="runner-b"
    )
    session_id = uuid4()
    engine_a.ensure(session_id, _ensure_request(generation=1))

    # Worker B kills/closes session generation 1.
    engine_b.close(session_id, generation=1)

    # Stale Worker A cannot ensure or execute on killed generation 1.
    with pytest.raises(RunnerError, match="killed and cannot be resumed") as ensure_err:
        engine_a.ensure(session_id, _ensure_request(generation=1))
    assert ensure_err.value.status_code == 409

    with pytest.raises(RunnerError, match="killed and cannot be resumed") as exec_err:
        engine_a.execute_existing(session_id, _exec_request(generation=1))
    assert exec_err.value.status_code == 409
    assert client.created_manifests == []

    # Direct store acquire also raises SessionKilledError.
    with pytest.raises(SessionKilledError):
        store.acquire(
            session_id,
            1,
            uuid4(),
            owner_id="runner-a",
            pod_name_factory=lambda f: f"pod-{f}",
            ttl_seconds=10.0,
        )


def test_uid_precondition_prevents_stale_worker_from_deleting_newer_pod() -> None:
    client = FakeKubernetesApiClient()
    store = InMemoryLeaseStore()
    engine = KubernetesSandboxEngine(config=_make_config(), k8s_client=client, lease_store=store)
    # Create a newer Pod with UID pod-uid-1
    manifest = build_sandbox_pod_spec(
        config=engine.config,
        pod_name="lumen-sbx-same-name",
        session_id=uuid4(),
        generation=2,
        execution_id=uuid4(),
        fence_token=2,
        owner_id="runner-b",
        image=PINNED_IMAGE,
        runtime_profile=RuntimeProfileRegistry.load().resolve("python-data-science"),
    )
    created = client.create_pod("lumen-sandboxes", manifest)
    assert created["metadata"]["uid"] == "pod-uid-1"

    # Attempt delete with stale UID -> returns False (412 precondition failed), newer Pod survives!
    deleted = engine._delete_pod_pinned("lumen-sbx-same-name", "pod-uid-stale-0")
    assert deleted is False
    assert ("lumen-sandboxes", "lumen-sbx-same-name") in client.pods


# --- 6. Cancellation state machine tests (AC-3, ADR-0038 §3) -----------------


def test_cancellation_state_machine_enforces_exact_cas_transitions() -> None:
    store = InMemoryLeaseStore()
    session_id = uuid4()
    execution_id = uuid4()
    lease = store.acquire(
        session_id,
        1,
        execution_id,
        owner_id="runner-a",
        pod_name_factory=lambda f: f"pod-{f}",
        ttl_seconds=30.0,
    )

    # Illegal jump ACTIVE -> CLEANUP_CONFIRMED is rejected!
    with pytest.raises(InvalidCancellationTransitionError):
        store.transition_state(
            session_id,
            1,
            execution_id,
            CancellationState.CLEANUP_CONFIRMED,
            fence_token=lease.fence_token,
        )

    # 1. ACTIVE -> CANCEL_REQUESTED (immediately blocks result publication)
    cancelled = store.request_cancel(session_id, 1, execution_id)
    assert cancelled is not None
    assert cancelled.state == CancellationState.CANCEL_REQUESTED
    with pytest.raises(StaleFenceError, match="cancelled"):
        store.publish_result(lease, {"status": "succeeded"})

    # Repeated Stop is idempotent and attaches to the same execution
    again = store.request_cancel(session_id, 1, execution_id)
    assert again == cancelled

    # Skipping TERMINATION_PENDING -> TERMINATED fails
    with pytest.raises(InvalidCancellationTransitionError):
        store.transition_state(
            session_id,
            1,
            execution_id,
            CancellationState.TERMINATED,
            fence_token=lease.fence_token,
        )

    # 2. CANCEL_REQUESTED -> TERMINATION_PENDING
    s2 = store.transition_state(
        session_id,
        1,
        execution_id,
        CancellationState.TERMINATION_PENDING,
        fence_token=lease.fence_token,
    )
    assert s2.state == CancellationState.TERMINATION_PENDING

    # 3. TERMINATION_PENDING -> TERMINATED
    s3 = store.transition_state(
        session_id,
        1,
        execution_id,
        CancellationState.TERMINATED,
        fence_token=lease.fence_token,
    )
    assert s3.state == CancellationState.TERMINATED

    # 4. TERMINATED -> CLEANUP_CONFIRMED
    s4 = store.transition_state(
        session_id,
        1,
        execution_id,
        CancellationState.CLEANUP_CONFIRMED,
        fence_token=lease.fence_token,
    )
    assert s4.state == CancellationState.CLEANUP_CONFIRMED
    assert s4.completed is True


def test_cancel_returns_retryable_503_and_quarantines_when_pod_teardown_uncertain() -> None:
    store = InMemoryLeaseStore()
    client = FakeKubernetesApiClient()
    engine = KubernetesSandboxEngine(
        config=_make_config(), k8s_client=client, lease_store=store, owner_id="runner-a"
    )
    session_id = uuid4()
    execution_id = uuid4()
    lease = store.acquire(
        session_id,
        1,
        execution_id,
        owner_id="runner-a",
        pod_name_factory=lambda f: make_sandbox_pod_name(session_id, 1, execution_id, f),
        ttl_seconds=30.0,
    )
    pod_spec = build_sandbox_pod_spec(
        config=engine.config,
        pod_name=lease.pod_name,
        session_id=session_id,
        generation=1,
        execution_id=execution_id,
        fence_token=lease.fence_token,
        owner_id="runner-a",
        image=PINNED_IMAGE,
        runtime_profile=RuntimeProfileRegistry.load().resolve("python-data-science"),
    )
    created = client.create_pod("lumen-sandboxes", pod_spec)
    store.bind_pod_uid(lease, created["metadata"]["uid"])

    # Simulate unreachable node / K8s API error during delete -> stay TERMINATION_PENDING & 503.
    client.fail_delete_with = KubernetesApiError("node unreachable", status_code=503)
    with pytest.raises(RunnerError, match="cancellation pending") as err:
        engine.cancel(session_id, 1, execution_id)
    assert err.value.status_code == 503
    current = store.get_lease(session_id, 1, execution_id)
    assert current is not None
    assert current.state == CancellationState.TERMINATION_PENDING
    assert lease.key in store.quarantined_leases()

    # Once connectivity recovers, retrying cancel completes TERMINATED -> CLEANUP_CONFIRMED!
    client.fail_delete_with = None
    res = engine.cancel(session_id, 1, execution_id)
    assert res["state"] == str(CancellationState.CLEANUP_CONFIRMED)
    assert lease.key not in store.quarantined_leases()
    assert client.pods == {}


# --- 7. Timeout, cleanup & binary transfer round-trip ------------------------


def test_timeout_returns_wall_clock_reason_and_always_cleans_up_pod() -> None:
    def raise_timeout(*_args: object) -> PodExecResult:
        raise TimeoutError("wall clock exceeded")

    client = FakeKubernetesApiClient(exec_handler=raise_timeout)
    engine = KubernetesSandboxEngine(config=_make_config(), k8s_client=client)

    result = engine.execute_existing(uuid4(), _exec_request(wall_clock_seconds=5))
    assert result["status"] == "timeout"
    assert result["termination_reason"] == "sandbox_limit_wall_clock"
    assert client.pods == {}
    assert len(client.deleted_calls) == 1
    assert client.deleted_calls[0][2] == "pod-uid-1"


def test_binary_input_staging_and_bounded_output_collection_round_trip() -> None:
    csv_input = b"id,value\n1,42\n"
    out_bytes = b"summary,42\n"

    def handle_exec(
        pod_name: str,
        container: str,
        command: list[str],
        stdin_data: bytes | None,
        timeout_seconds: float | None,
    ) -> PodExecResult:
        del pod_name, command, timeout_seconds
        if container == "input-staging":
            assert stdin_data == csv_input
            return PodExecResult(exit_code=0)
        assert container == "sandbox"
        return PodExecResult(
            exit_code=0,
            stdout="computed\n",
            output_files=(
                {"filename": "summary.csv", "content_type": "text/csv", "data": out_bytes},
            ),
        )

    client = FakeKubernetesApiClient(exec_handler=handle_exec)
    engine = KubernetesSandboxEngine(config=_make_config(), k8s_client=client)

    transfer = Transfer(
        inputs=[
            InputFile(
                manifest=InputManifest(
                    ref_id=uuid4(),
                    revision_id=uuid4(),
                    dest_path="data/input.csv",
                    content_type="text/csv",
                    size=len(csv_input),
                    sha256=hashlib.sha256(csv_input).hexdigest(),
                ),
                body=io.BytesIO(csv_input),
            )
        ]
    )

    result = engine.execute_existing(uuid4(), _exec_request(), transfer=transfer)
    assert result["status"] == "succeeded"
    assert result["stdout"] == "computed\n"
    assert len(transfer.outputs) == 1
    assert transfer.outputs[0].filename == "summary.csv"
    assert transfer.outputs[0].sha256 == hashlib.sha256(out_bytes).hexdigest()
    assert transfer.outputs[0].body.read() == out_bytes
    assert client.pods == {}


# --- 8. Periodic orphan Pod reconciliation (AC-3) ----------------------------


def test_reconcile_orphan_pods_cleans_orphans_expired_and_zombies_while_preserving_active() -> None:
    clock = FakeClock(5000.0)
    store = InMemoryLeaseStore(clock=clock)
    client = FakeKubernetesApiClient()
    engine = KubernetesSandboxEngine(
        config=_make_config(lease_ttl_seconds=30.0),
        k8s_client=client,
        lease_store=store,
        owner_id="reconciler-1",
    )
    profile = RuntimeProfileRegistry.load().resolve("python-data-science")

    # 1. Active unexpired execution Pod -> MUST be preserved!
    active_sid, active_eid = uuid4(), uuid4()
    active_lease = store.acquire(
        active_sid,
        1,
        active_eid,
        owner_id="runner-live",
        pod_name_factory=lambda f: make_sandbox_pod_name(active_sid, 1, active_eid, f),
        ttl_seconds=60.0,
    )
    active_pod = client.create_pod(
        "lumen-sandboxes",
        build_sandbox_pod_spec(
            config=engine.config,
            pod_name=active_lease.pod_name,
            session_id=active_sid,
            generation=1,
            execution_id=active_eid,
            fence_token=active_lease.fence_token,
            owner_id="runner-live",
            image=PINNED_IMAGE,
            runtime_profile=profile,
        ),
    )
    store.bind_pod_uid(active_lease, active_pod["metadata"]["uid"])

    # 2. Expired lease Pod -> MUST be adopted under fence+1 and deleted!
    exp_sid, exp_eid = uuid4(), uuid4()
    exp_lease = store.acquire(
        exp_sid,
        1,
        exp_eid,
        owner_id="runner-crashed",
        pod_name_factory=lambda f: make_sandbox_pod_name(exp_sid, 1, exp_eid, f),
        ttl_seconds=5.0,
    )
    exp_pod = client.create_pod(
        "lumen-sandboxes",
        build_sandbox_pod_spec(
            config=engine.config,
            pod_name=exp_lease.pod_name,
            session_id=exp_sid,
            generation=1,
            execution_id=exp_eid,
            fence_token=exp_lease.fence_token,
            owner_id="runner-crashed",
            image=PINNED_IMAGE,
            runtime_profile=profile,
        ),
    )
    store.bind_pod_uid(exp_lease, exp_pod["metadata"]["uid"])

    # 3. Untracked orphan Pod (no lease in store) -> MUST be deleted!
    orphan_name = "lumen-sbx-orphan-g1-deadbeef-f1"
    client.create_pod(
        "lumen-sandboxes",
        build_sandbox_pod_spec(
            config=engine.config,
            pod_name=orphan_name,
            session_id=uuid4(),
            generation=1,
            execution_id=uuid4(),
            fence_token=1,
            owner_id="runner-gone",
            image=PINNED_IMAGE,
            runtime_profile=profile,
        ),
    )

    # 4. Stale-fence zombie Pod for active execution (fence=0 < current fence=1) -> MUST be deleted!
    zombie_name = "lumen-sbx-zombie-g1-stale-f0"
    client.create_pod(
        "lumen-sandboxes",
        build_sandbox_pod_spec(
            config=engine.config,
            pod_name=zombie_name,
            session_id=active_sid,
            generation=1,
            execution_id=active_eid,
            fence_token=0,
            owner_id="runner-split-brain",
            image=PINNED_IMAGE,
            runtime_profile=profile,
        ),
    )

    # Advance clock so exp_lease expires (5s) while active_lease remains valid (60s).
    clock.advance(10.0)
    summary = engine.reconcile_orphan_pods()

    assert active_lease.pod_name in summary["active_preserved"]
    assert ("lumen-sandboxes", active_lease.pod_name) in client.pods

    assert exp_lease.pod_name in summary["deleted_pods"]
    assert orphan_name in summary["deleted_pods"]
    assert zombie_name in summary["deleted_pods"]
    assert ("lumen-sandboxes", exp_lease.pod_name) not in client.pods
    assert ("lumen-sandboxes", orphan_name) not in client.pods
    assert ("lumen-sandboxes", zombie_name) not in client.pods

    # Expired lease was adopted with strictly higher fence token and confirmed cleaned up.
    final_exp = store.get_lease(exp_sid, 1, exp_eid)
    assert final_exp is not None
    assert final_exp.fence_token == 2
    assert final_exp.state == CancellationState.CLEANUP_CONFIRMED


# --- 9. Backend factory, provider capability matrix & FastAPI integration ----


def test_backend_factory_selection_and_provider_capability_matrix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(BACKEND_ENV, raising=False)
    assert configured_backend() == "docker"

    monkeypatch.setenv(BACKEND_ENV, "kubernetes")
    assert configured_backend() == "kubernetes"

    monkeypatch.setenv(BACKEND_ENV, "unknown-driver")
    with pytest.raises(RunnerError, match="unsupported SANDBOX_BACKEND"):
        configured_backend()

    with pytest.raises(RunnerError, match="unsupported sandbox backend"):
        create_engine("invalid")

    # Provider capability matrix never claims unverified parity (AC-4)
    assert PROVIDER_CAPABILITY_MATRIX["gke"]["status"] == "supported_initial"
    assert PROVIDER_CAPABILITY_MATRIX["gke"]["runtime_class"] == "gvisor"
    assert PROVIDER_CAPABILITY_MATRIX["gke"]["default_enabled"] is False
    assert PROVIDER_CAPABILITY_MATRIX["aks"]["status"] == "planned_unverified"
    assert PROVIDER_CAPABILITY_MATRIX["eks"]["status"] == "unsupported_unverified"
    assert PROVIDER_CAPABILITY_MATRIX["eks"]["runtime_class"] is None


def test_fastapi_endpoints_serve_kubernetes_backend_behind_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "k" * 48
    monkeypatch.setenv(auth.TOKEN_ENV, secret)
    client = FakeKubernetesApiClient()
    engine = KubernetesSandboxEngine(config=_make_config(), k8s_client=client)
    main.get_engine.cache_clear()
    monkeypatch.setattr(main, "get_engine", lambda: engine)

    http = TestClient(main.app)
    headers = {auth.TOKEN_HEADER: secret}

    assert http.get("/ready").status_code == 401
    ready = http.get("/ready", headers=headers)
    assert ready.status_code == 200
    assert ready.json()["backend"] == "kubernetes"
    assert ready.json()["runtime_class"] == "gvisor"

    profiles = http.get("/profiles", headers=headers)
    assert profiles.status_code == 200
    assert profiles.json()["backend"] == "kubernetes"
    assert "provider_capability_matrix" in profiles.json()

    sid = str(uuid4())
    ensured = http.put(
        f"/sessions/{sid}",
        headers=headers,
        json={
            "generation": 1,
            "profile": "hardened",
            "runtime_profile": "python-data-science",
            "image": PINNED_IMAGE,
            "container": {"runtime": "runsc"},
        },
    )
    assert ensured.status_code == 200
    assert ensured.json()["runtime_class"] == "gvisor"

    inspected = http.get(f"/sessions/{sid}", headers=headers)
    assert inspected.status_code == 200
    assert inspected.json()["backend"] == "kubernetes"

    cancelled = http.post(
        f"/sessions/{sid}/cancel",
        headers=headers,
        json={"generation": 1, "execution_id": str(uuid4())},
    )
    assert cancelled.status_code == 200
