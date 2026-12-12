"""Kubernetes-native hardened sandbox runner backend (Issue #1066, ADR-0038).

Executes isolated code sessions as ephemeral bare Pods in a dedicated
``lumen-sandboxes`` namespace—eliminating the single-host Docker socket while
enforcing:
- Configurable ``RuntimeClass`` isolation (``gvisor`` on GKE first; extensible
  to ``kata`` / ``kata-vm-isolation``), failing closed if missing or unverified
  (never falling back to ``runc``).
- Pod Security Restricted compliance: ``automountServiceAccountToken: false``,
  ``enableServiceLinks: false``, ``runAsNonRoot: true``, ``readOnlyRootFilesystem: true``,
  ``allowPrivilegeEscalation: false``, dropped ``ALL`` capabilities,
  ``seccompProfile: RuntimeDefault``, zero host namespaces, and bounded
  ``emptyDir`` scratch volumes with a read-only ``/workspace/inputs`` mount.
- Strict CPU, memory, ephemeral-storage, and ``activeDeadlineSeconds`` quotas.
- Hash-verified immutable runtime profile image enforcement (PR #1215 / #1067).
- Distributed execution leases with monotonic fencing tokens, explicit
  ``CANCEL_REQUESTED -> TERMINATION_PENDING -> TERMINATED -> CLEANUP_CONFIRMED``
  cancellation state machine, UID-preconditioned Pod deletion, and periodic
  orphan Pod reconciliation.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import mimetypes
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from uuid import UUID, uuid4

from lumen_sandbox_runner.backends.fencing import (
    CancellationState,
    ExecutionLease,
    FenceError,
    InMemoryLeaseStore,
    LeaseStore,
    SessionKilledError,
)
from lumen_sandbox_runner.binary import OutputFile, Transfer, relative_input_path
from lumen_sandbox_runner.commands import MODEL_LAUNCH
from lumen_sandbox_runner.engine import RunnerError
from lumen_sandbox_runner.hardened import HARDENED_IDLE_COMMAND, HARDENED_UID
from lumen_sandbox_runner.models import ContainerPolicy, EnsureSessionRequest, ExecuteRequest
from lumen_sandbox_runner.profiles import (
    ProfileVerificationError,
    RuntimeProfileManifest,
    RuntimeProfileRegistry,
)

#: Approved isolated Kubernetes RuntimeClasses (ADR-0038 §2).
APPROVED_RUNTIME_CLASSES: frozenset[str] = frozenset({"gvisor", "kata", "kata-vm-isolation"})

#: Runtime handlers that are explicitly forbidden as fallback targets.
FORBIDDEN_RUNTIME_HANDLERS: frozenset[str] = frozenset({"", "runc", "crun", "default", "docker"})

#: Expected RuntimeClass handler names for each approved RuntimeClass.
RUNTIME_CLASS_HANDLERS: Mapping[str, frozenset[str]] = {
    "gvisor": frozenset({"gvisor", "runsc"}),
    "kata": frozenset({"kata", "kata-clh", "kata-qemu", "kata-vm-isolation"}),
    "kata-vm-isolation": frozenset({"kata-vm-isolation", "kata"}),
}

#: Explicit managed-Kubernetes provider capability matrix (Issue #1066 AC-4, ADR-0038 §2).
#: Never claim unverified parity across providers.
PROVIDER_CAPABILITY_MATRIX: Mapping[str, Mapping[str, object]] = {
    "gke": {
        "status": "supported_initial",
        "runtime_class": "gvisor",
        "handler": "gvisor",
        "node_os": "Container-Optimized OS (GKE Sandbox)",
        "network_policy_enforced": True,
        "default_enabled": False,
        "notes": (
            "Initial Kubernetes sandbox overlay target (GKE Standard + GKE Sandbox). "
            "Remains disabled until operator canary confirms runtime, NetworkPolicy, "
            "IMDS denial, and PID limits."
        ),
    },
    "aks": {
        "status": "planned_unverified",
        "runtime_class": "kata-vm-isolation",
        "handler": "kata-vm-isolation",
        "node_os": "Azure Linux (Kata Pod Sandboxing)",
        "network_policy_enforced": None,
        "default_enabled": False,
        "notes": (
            "Follow-up overlay pending AKS cluster-version, CNI, mount, PID, and "
            "overhead conformance verification (v2 preview excluded)."
        ),
    },
    "eks": {
        "status": "unsupported_unverified",
        "runtime_class": None,
        "handler": None,
        "node_os": "EC2 managed nodes with verified isolated runtime (Fargate excluded)",
        "network_policy_enforced": False,
        "default_enabled": False,
        "notes": (
            "Disabled until a concrete EC2 node/runtime/CNI combination passes conformance. "
            "EKS Fargate is excluded because VPC CNI NetworkPolicy does not apply to Fargate."
        ),
    },
}

_DIGEST_REF_RE = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_FORBIDDEN_NAMESPACES = frozenset({"", "default", "kube-system", "kube-public", "kube-node-lease"})
_DISALLOWED_VOLUME_SOURCES = frozenset(
    {
        "hostPath",
        "secret",
        "projected",
        "configMap",
        "downwardAPI",
        "persistentVolumeClaim",
        "csi",
        "nfs",
        "iscsi",
    }
)

_MANAGED_LABEL = "lumen.dev/sandbox-managed"
_SESSION_LABEL = "lumen.dev/session-id"
_GENERATION_LABEL = "lumen.dev/generation"
_EXECUTION_LABEL = "lumen.dev/execution-id"
_FENCE_LABEL = "lumen.dev/fence-token"
_PROFILE_LABEL = "lumen.dev/runtime-profile"

_WORKSPACE_ROOT = "/workspace"
_WORKDIR = "/workspace/work"
_INPUTS_DIR = "/workspace/inputs"
_OUTPUT_DIR = "/workspace/work/output"
_TMP_DIR = "/tmp"
_EXECUTION_CONTAINER = "sandbox"
_STAGING_INIT_CONTAINER = "input-staging"
_MAX_STREAM_CHARS = 256 * 1024
_MAX_OUTPUT_FILES = 64

_CURATED_POD_ENV: dict[str, str] = {
    "HOME": f"{_WORKDIR}/.home",
    "TMPDIR": f"{_WORKDIR}/.tmp",
    "MPLCONFIGDIR": f"{_WORKDIR}/.tmp/matplotlib",
    "MPLBACKEND": "Agg",
    "LANG": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
    "LUMEN_DUCKDB_DISABLE_EXTERNAL_ACCESS": "1",
    "LUMEN_OUTPUT_DIR": _OUTPUT_DIR,
}


class KubernetesApiError(RuntimeError):
    """Error returned by the Kubernetes API server."""

    def __init__(self, message: str, *, status_code: int = 500, reason: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason


@dataclass(frozen=True, slots=True)
class PodExecResult:
    """Result of executing a command inside a sandbox Pod container."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""
    output_files: tuple[dict[str, object], ...] = ()


class KubernetesApiClient(Protocol):
    """Minimal HTTP/API boundary to Kubernetes (ADR-0004: HTTP boundary, no heavy SDK)."""

    def get_runtime_class(self, name: str) -> dict[str, Any]: ...

    def create_pod(self, namespace: str, pod_manifest: dict[str, Any]) -> dict[str, Any]: ...

    def get_pod(self, namespace: str, name: str) -> dict[str, Any]: ...

    def list_pods(self, namespace: str, *, label_selector: str) -> list[dict[str, Any]]: ...

    def delete_pod(
        self,
        namespace: str,
        name: str,
        *,
        uid: str | None = None,
        grace_period_seconds: int = 0,
    ) -> None: ...

    def exec_in_pod(
        self,
        namespace: str,
        name: str,
        *,
        container: str,
        command: list[str],
        stdin_data: bytes | None = None,
        timeout_seconds: float | None = None,
    ) -> PodExecResult: ...

    def get_pod_logs(
        self,
        namespace: str,
        name: str,
        *,
        container: str,
        limit_bytes: int | None = None,
    ) -> str: ...


class InClusterKubernetesClient:
    """Zero-dependency HTTPS client for Kubernetes in-cluster ServiceAccount API calls.

    Reads the mounted ServiceAccount token and CA bundle, disables ambient proxies,
    enforces TLS certificate verification, and pins Pod deletions with
    ``DeleteOptions.preconditions.uid`` per ADR-0038 §3.
    """

    def __init__(
        self,
        *,
        api_server: str | None = None,
        token_path: Path = Path("/var/run/secrets/kubernetes.io/serviceaccount/token"),
        ca_cert_path: Path = Path("/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"),
        request_timeout: float = 15.0,
    ) -> None:
        if api_server is None:
            host = os.getenv("KUBERNETES_SERVICE_HOST", "").strip()
            port = os.getenv("KUBERNETES_SERVICE_PORT_HTTPS") or os.getenv(
                "KUBERNETES_SERVICE_PORT", "443"
            )
            if not host:
                raise KubernetesApiError(
                    "KUBERNETES_SERVICE_HOST is not configured", status_code=503
                )
            api_server = f"https://{host}:{port}"
        self._api_server = api_server.rstrip("/")
        self._token_path = token_path
        self._ca_cert_path = ca_cert_path
        self._timeout = request_timeout

    def _bearer_token(self) -> str:
        try:
            token = self._token_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise KubernetesApiError(
                "Kubernetes ServiceAccount token unavailable", status_code=503
            ) from exc
        if not token:
            raise KubernetesApiError("Kubernetes ServiceAccount token is empty", status_code=503)
        return token

    def _ssl_context(self) -> ssl.SSLContext:
        if not self._ca_cert_path.is_file():
            raise KubernetesApiError("Kubernetes API CA bundle unavailable", status_code=503)
        return ssl.create_default_context(cafile=str(self._ca_cert_path))

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        query: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        url = f"{self._api_server}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {self._bearer_token()}",
            "Accept": "application/json",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=self._ssl_context()),
        )
        try:
            with opener.open(req, timeout=self._timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            reason = ""
            message = f"Kubernetes API {method} {path} returned {exc.code}"
            with contextlib.suppress(ValueError):
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    reason = str(parsed.get("reason") or "")
                    if parsed.get("message"):
                        message = str(parsed["message"])
            raise KubernetesApiError(message, status_code=exc.code, reason=reason) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise KubernetesApiError(
                f"Kubernetes API transport error on {method} {path}: {exc}", status_code=503
            ) from exc

    def get_runtime_class(self, name: str) -> dict[str, Any]:
        quoted = urllib.parse.quote(name, safe="")
        return self._request_json("GET", f"/apis/node.k8s.io/v1/runtimeclasses/{quoted}")

    def create_pod(self, namespace: str, pod_manifest: dict[str, Any]) -> dict[str, Any]:
        ns = urllib.parse.quote(namespace, safe="")
        return self._request_json("POST", f"/api/v1/namespaces/{ns}/pods", payload=pod_manifest)

    def get_pod(self, namespace: str, name: str) -> dict[str, Any]:
        ns = urllib.parse.quote(namespace, safe="")
        pod = urllib.parse.quote(name, safe="")
        return self._request_json("GET", f"/api/v1/namespaces/{ns}/pods/{pod}")

    def list_pods(self, namespace: str, *, label_selector: str) -> list[dict[str, Any]]:
        ns = urllib.parse.quote(namespace, safe="")
        data = self._request_json(
            "GET",
            f"/api/v1/namespaces/{ns}/pods",
            query={"labelSelector": label_selector},
        )
        items = data.get("items")
        return list(items) if isinstance(items, list) else []

    def delete_pod(
        self,
        namespace: str,
        name: str,
        *,
        uid: str | None = None,
        grace_period_seconds: int = 0,
    ) -> None:
        ns = urllib.parse.quote(namespace, safe="")
        pod = urllib.parse.quote(name, safe="")
        delete_options: dict[str, Any] = {
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "gracePeriodSeconds": grace_period_seconds,
            "propagationPolicy": "Foreground",
        }
        if uid is not None:
            delete_options["preconditions"] = {"uid": uid}
        self._request_json("DELETE", f"/api/v1/namespaces/{ns}/pods/{pod}", payload=delete_options)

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
        del namespace, name, container, command, stdin_data, timeout_seconds
        raise KubernetesApiError(
            "streaming pod exec transport requires WebSocket/SPDY exec driver",
            status_code=501,
            reason="NotImplemented",
        )

    def get_pod_logs(
        self,
        namespace: str,
        name: str,
        *,
        container: str,
        limit_bytes: int | None = None,
    ) -> str:
        ns = urllib.parse.quote(namespace, safe="")
        pod = urllib.parse.quote(name, safe="")
        query: dict[str, str] = {"container": container}
        if limit_bytes is not None:
            query["limitBytes"] = str(limit_bytes)
        url = f"{self._api_server}/api/v1/namespaces/{ns}/pods/{pod}/log"
        url = f"{url}?{urllib.parse.urlencode(query)}"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {self._bearer_token()}"},
            method="GET",
        )
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=self._ssl_context()),
        )
        try:
            with opener.open(req, timeout=self._timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise KubernetesApiError(
                f"Kubernetes API log read returned {exc.code}", status_code=exc.code
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise KubernetesApiError(
                f"Kubernetes API log transport error: {exc}", status_code=503
            ) from exc


def _is_digest_pinned(image: str) -> bool:
    return bool(image) and ":latest" not in image and _DIGEST_REF_RE.fullmatch(image) is not None


def _format_millicores(cpus: float) -> str:
    millis = max(10, int(round(cpus * 1000)))
    return f"{millis}m"


def _format_bytes(size_bytes: int) -> str:
    mib = max(1, (size_bytes + (1024 * 1024) - 1) // (1024 * 1024))
    return f"{mib}Mi"


@dataclass(frozen=True, slots=True)
class KubernetesConfig:
    """Validated deployment configuration for the Kubernetes sandbox backend."""

    namespace: str = "lumen-sandboxes"
    runtime_class_name: str = "gvisor"
    provider: str = "gke"
    image: str = ""
    service_account_name: str = "lumen-sandbox-exec"
    node_pool_label_key: str = "lumen.dev/sandbox-pool"
    node_pool_label_value: str = "true"
    node_taint_key: str = "lumen.dev/workload"
    node_taint_value: str = "sandbox"
    node_taint_effect: str = "NoSchedule"
    default_cpus: float = 1.0
    max_cpus: float = 2.0
    default_memory_bytes: int = 512 * 1024 * 1024
    max_memory_bytes: int = 2 * 1024 * 1024 * 1024
    default_ephemeral_storage_bytes: int = 256 * 1024 * 1024
    max_ephemeral_storage_bytes: int = 1024 * 1024 * 1024
    default_wall_clock_seconds: int = 30
    max_wall_clock_seconds: int = 300
    lease_ttl_seconds: float = 60.0
    max_output_bytes: int = 32 * 1024 * 1024
    pod_uid_user: int = HARDENED_UID
    pod_gid_group: int = HARDENED_UID
    runtime_profile: str = "python-data-science"
    profile_images: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (
            self.namespace in _FORBIDDEN_NAMESPACES
            or _DNS_LABEL_RE.fullmatch(self.namespace) is None
        ):
            raise RunnerError(
                f"invalid sandbox Kubernetes namespace {self.namespace!r}: "
                "must be a dedicated non-system namespace",
                status_code=500,
            )
        if self.runtime_class_name not in APPROVED_RUNTIME_CLASSES:
            raise RunnerError(
                f"unsupported or missing RuntimeClass {self.runtime_class_name!r}: "
                f"must be one of {sorted(APPROVED_RUNTIME_CLASSES)}; "
                "fallback to runc is forbidden",
                status_code=500,
            )
        if not _is_digest_pinned(self.image):
            raise RunnerError(
                f"sandbox image {self.image!r} must be digest-pinned with @sha256:<64 hex> "
                "and never :latest",
                status_code=500,
            )
        for profile_key, profile_image in self.profile_images.items():
            if not _is_digest_pinned(profile_image):
                raise RunnerError(
                    f"profile image for {profile_key!r} must be digest-pinned with @sha256",
                    status_code=500,
                )
        if self.pod_uid_user <= 0 or self.pod_gid_group <= 0:
            raise RunnerError(
                "Kubernetes sandbox Pods must run as non-root UID/GID", status_code=500
            )
        if self.default_cpus <= 0 or self.max_cpus < self.default_cpus:
            raise RunnerError("invalid sandbox CPU bounds", status_code=500)
        if self.default_memory_bytes < 64 * 1024 * 1024 or (
            self.max_memory_bytes < self.default_memory_bytes
        ):
            raise RunnerError("invalid sandbox memory bounds", status_code=500)
        if self.default_ephemeral_storage_bytes < 16 * 1024 * 1024 or (
            self.max_ephemeral_storage_bytes < self.default_ephemeral_storage_bytes
        ):
            raise RunnerError("invalid sandbox ephemeral-storage bounds", status_code=500)
        if self.default_wall_clock_seconds < 1 or (
            self.max_wall_clock_seconds < self.default_wall_clock_seconds
        ):
            raise RunnerError("invalid sandbox wall-clock deadline bounds", status_code=500)
        if self.lease_ttl_seconds <= 0:
            raise RunnerError("sandbox lease TTL must be positive", status_code=500)

    @classmethod
    def from_env(cls) -> KubernetesConfig:
        raw_profile_images = os.getenv("SANDBOX_K8S_PROFILE_IMAGES_JSON", "").strip()
        profile_images: dict[str, str] = {}
        if raw_profile_images:
            try:
                parsed = json.loads(raw_profile_images)
            except json.JSONDecodeError as exc:
                raise RunnerError(
                    "SANDBOX_K8S_PROFILE_IMAGES_JSON is not valid JSON", status_code=500
                ) from exc
            if not isinstance(parsed, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in parsed.items()
            ):
                raise RunnerError(
                    "SANDBOX_K8S_PROFILE_IMAGES_JSON must map profile ids to digest-pinned images",
                    status_code=500,
                )
            profile_images = parsed

        return cls(
            namespace=os.getenv("SANDBOX_K8S_NAMESPACE", "lumen-sandboxes").strip(),
            runtime_class_name=os.getenv("SANDBOX_K8S_RUNTIME_CLASS", "gvisor").strip(),
            provider=os.getenv("SANDBOX_K8S_PROVIDER", "gke").strip().lower(),
            image=os.getenv("SANDBOX_IMAGE", "").strip(),
            service_account_name=os.getenv(
                "SANDBOX_K8S_SERVICE_ACCOUNT", "lumen-sandbox-exec"
            ).strip(),
            default_cpus=float(os.getenv("SANDBOX_K8S_DEFAULT_CPUS", "1.0")),
            max_cpus=float(os.getenv("SANDBOX_K8S_MAX_CPUS", "2.0")),
            default_memory_bytes=int(
                os.getenv("SANDBOX_K8S_DEFAULT_MEMORY_BYTES", str(512 * 1024 * 1024))
            ),
            max_memory_bytes=int(
                os.getenv("SANDBOX_K8S_MAX_MEMORY_BYTES", str(2 * 1024 * 1024 * 1024))
            ),
            default_ephemeral_storage_bytes=int(
                os.getenv("SANDBOX_K8S_DEFAULT_EPHEMERAL_BYTES", str(256 * 1024 * 1024))
            ),
            max_ephemeral_storage_bytes=int(
                os.getenv("SANDBOX_K8S_MAX_EPHEMERAL_BYTES", str(1024 * 1024 * 1024))
            ),
            default_wall_clock_seconds=int(os.getenv("SANDBOX_K8S_DEFAULT_WALL_CLOCK", "30")),
            max_wall_clock_seconds=int(os.getenv("SANDBOX_K8S_MAX_WALL_CLOCK", "300")),
            lease_ttl_seconds=float(os.getenv("SANDBOX_K8S_LEASE_TTL_SECONDS", "60")),
            runtime_profile=os.getenv("SANDBOX_RUNTIME_PROFILE", "python-data-science").strip(),
            profile_images=profile_images,
        )


def make_sandbox_pod_name(
    session_id: UUID, generation: int, execution_id: UUID, fence_token: int
) -> str:
    """Generate a unique DNS-1123 Pod name bound to one execution attempt and fence."""
    short_session = session_id.hex[:8]
    short_exec = execution_id.hex[:8]
    name = f"lumen-sbx-{short_session}-g{generation}-{short_exec}-f{fence_token}"
    return name[:63].rstrip("-")


def build_sandbox_pod_spec(
    *,
    config: KubernetesConfig,
    pod_name: str,
    session_id: UUID,
    generation: int,
    execution_id: UUID,
    fence_token: int,
    owner_id: str,
    image: str,
    runtime_profile: RuntimeProfileManifest,
    policy: ContainerPolicy | None = None,
    wall_clock_seconds: int | None = None,
    has_staged_inputs: bool = False,
) -> dict[str, Any]:
    """Construct a hardened Pod Security Restricted bare-Pod manifest (ADR-0038 §2)."""
    if not _is_digest_pinned(image):
        raise RunnerError(
            "cannot build sandbox Pod spec without a digest-pinned image", status_code=422
        )
    if _DNS_LABEL_RE.fullmatch(pod_name) is None:
        raise RunnerError(f"invalid sandbox Pod name: {pod_name!r}", status_code=500)

    requested_cpus = (
        policy.cpus if policy is not None and policy.cpus is not None else config.default_cpus
    )
    effective_cpus = min(requested_cpus, config.max_cpus)

    requested_mem = (
        policy.memory_bytes
        if policy is not None and policy.memory_bytes is not None
        else config.default_memory_bytes
    )
    effective_mem = min(requested_mem, config.max_memory_bytes)

    requested_scratch = (
        policy.scratch_bytes
        if policy is not None and policy.scratch_bytes is not None
        else config.default_ephemeral_storage_bytes
    )
    effective_ephemeral = min(requested_scratch, config.max_ephemeral_storage_bytes)

    requested_deadline = (
        wall_clock_seconds
        or (policy.wall_clock_seconds if policy is not None else None)
        or config.default_wall_clock_seconds
    )
    active_deadline_seconds = max(1, min(int(requested_deadline), config.max_wall_clock_seconds))

    cpu_limit = _format_millicores(effective_cpus)
    cpu_request = _format_millicores(min(effective_cpus, max(0.1, effective_cpus / 2)))
    mem_limit = _format_bytes(effective_mem)
    mem_request = _format_bytes(min(effective_mem, max(64 * 1024 * 1024, effective_mem // 2)))
    ephemeral_limit = _format_bytes(effective_ephemeral)
    scratch_size_limit = _format_bytes(max(16 * 1024 * 1024, effective_ephemeral // 2))
    inputs_size_limit = _format_bytes(max(16 * 1024 * 1024, effective_ephemeral // 4))
    tmp_size_limit = _format_bytes(max(16 * 1024 * 1024, effective_ephemeral // 4))

    container_security_context: dict[str, Any] = {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "runAsNonRoot": True,
        "runAsUser": config.pod_uid_user,
        "runAsGroup": config.pod_gid_group,
        "privileged": False,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }

    env_list = [{"name": key, "value": value} for key, value in sorted(_CURATED_POD_ENV.items())]

    tolerations: list[dict[str, str]] = [
        {
            "key": config.node_taint_key,
            "operator": "Equal",
            "value": config.node_taint_value,
            "effect": config.node_taint_effect,
        }
    ]
    if config.provider == "gke" and config.runtime_class_name == "gvisor":
        tolerations.append(
            {
                "key": "sandbox.gke.io/runtime",
                "operator": "Equal",
                "value": "gvisor",
                "effect": "NoSchedule",
            }
        )

    pod_spec: dict[str, Any] = {
        "runtimeClassName": config.runtime_class_name,
        "restartPolicy": "Never",
        "serviceAccountName": config.service_account_name,
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "hostNetwork": False,
        "hostPID": False,
        "hostIPC": False,
        "shareProcessNamespace": False,
        "activeDeadlineSeconds": active_deadline_seconds,
        "terminationGracePeriodSeconds": 5,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": config.pod_uid_user,
            "runAsGroup": config.pod_gid_group,
            "fsGroup": config.pod_gid_group,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "tolerations": tolerations,
        "affinity": {
            "nodeAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": {
                    "nodeSelectorTerms": [
                        {
                            "matchExpressions": [
                                {
                                    "key": "kubernetes.io/os",
                                    "operator": "In",
                                    "values": ["linux"],
                                },
                                {
                                    "key": config.node_pool_label_key,
                                    "operator": "In",
                                    "values": [config.node_pool_label_value],
                                },
                            ]
                        }
                    ]
                }
            }
        },
        "containers": [
            {
                "name": _EXECUTION_CONTAINER,
                "image": image,
                "imagePullPolicy": "IfNotPresent",
                "command": list(HARDENED_IDLE_COMMAND),
                "workingDir": _WORKDIR,
                "env": env_list,
                "securityContext": dict(container_security_context),
                "resources": {
                    "requests": {
                        "cpu": cpu_request,
                        "memory": mem_request,
                        "ephemeral-storage": ephemeral_limit,
                    },
                    "limits": {
                        "cpu": cpu_limit,
                        "memory": mem_limit,
                        "ephemeral-storage": ephemeral_limit,
                    },
                },
                "volumeMounts": [
                    {"name": "workspace", "mountPath": _WORKDIR, "readOnly": False},
                    {"name": "inputs", "mountPath": _INPUTS_DIR, "readOnly": True},
                    {"name": "tmp", "mountPath": _TMP_DIR, "readOnly": False},
                ],
            }
        ],
        "volumes": [
            {"name": "workspace", "emptyDir": {"sizeLimit": scratch_size_limit}},
            {"name": "inputs", "emptyDir": {"sizeLimit": inputs_size_limit}},
            {"name": "tmp", "emptyDir": {"sizeLimit": tmp_size_limit}},
        ],
    }

    if has_staged_inputs:
        # Trusted staging initContainer receives bounded binary inputs while the
        # execution container only ever mounts `/workspace/inputs` read-only (ADR-0038 §4).
        pod_spec["initContainers"] = [
            {
                "name": _STAGING_INIT_CONTAINER,
                "image": image,
                "imagePullPolicy": "IfNotPresent",
                "command": ["python3", "-I", "-S", "-c", "import sys; sys.exit(0)"],
                "env": env_list,
                "securityContext": dict(container_security_context),
                "resources": {
                    "requests": {
                        "cpu": "100m",
                        "memory": "64Mi",
                        "ephemeral-storage": inputs_size_limit,
                    },
                    "limits": {
                        "cpu": "250m",
                        "memory": "128Mi",
                        "ephemeral-storage": inputs_size_limit,
                    },
                },
                "volumeMounts": [
                    {"name": "inputs", "mountPath": _INPUTS_DIR, "readOnly": False},
                    {"name": "tmp", "mountPath": _TMP_DIR, "readOnly": False},
                ],
            }
        ]

    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name,
            "namespace": config.namespace,
            "labels": {
                "app.kubernetes.io/part-of": "lumen",
                "app.kubernetes.io/component": "sandbox-execution",
                _MANAGED_LABEL: "true",
                _SESSION_LABEL: str(session_id),
                _GENERATION_LABEL: str(generation),
                _EXECUTION_LABEL: str(execution_id),
                _FENCE_LABEL: str(fence_token),
                _PROFILE_LABEL: runtime_profile.profile_id,
            },
            "annotations": {
                "lumen.dev/runtime-profile-sha256": runtime_profile.manifest_sha256,
                "lumen.dev/image-digest": image.partition("@")[2],
                "lumen.dev/lease-owner": owner_id,
            },
        },
        "spec": pod_spec,
    }


def verify_admitted_pod(
    admitted: Mapping[str, Any],
    *,
    config: KubernetesConfig,
    expected_image: str,
) -> str:
    """Fail-closed admission read-back check (ADR-0038 §2).

    Verifies that Kubernetes admission/mutating webhooks did not weaken isolation,
    strip ``runtimeClassName``, inject Secret/projected volumes, or override the
    digest-pinned image before any code or tenant data is released to the Pod.
    """
    metadata = admitted.get("metadata") or {}
    pod_uid = metadata.get("uid")
    if not isinstance(pod_uid, str) or not pod_uid.strip():
        raise RunnerError("admitted sandbox Pod is missing metadata.uid", status_code=503)

    spec = admitted.get("spec") or {}
    if spec.get("runtimeClassName") != config.runtime_class_name:
        raise RunnerError(
            f"admitted sandbox Pod runtimeClassName mismatch: "
            f"expected {config.runtime_class_name!r}, got {spec.get('runtimeClassName')!r}",
            status_code=503,
        )
    if spec.get("automountServiceAccountToken") is not False:
        raise RunnerError(
            "admitted sandbox Pod must set automountServiceAccountToken=false", status_code=503
        )
    if spec.get("enableServiceLinks") is not False:
        raise RunnerError(
            "admitted sandbox Pod must set enableServiceLinks=false", status_code=503
        )
    if spec.get("restartPolicy") != "Never":
        raise RunnerError("admitted sandbox Pod must use restartPolicy=Never", status_code=503)
    for host_flag in ("hostNetwork", "hostPID", "hostIPC", "shareProcessNamespace"):
        if spec.get(host_flag):
            raise RunnerError(
                f"admitted sandbox Pod cannot enable {host_flag}", status_code=503
            )

    pod_sc = spec.get("securityContext") or {}
    if pod_sc.get("runAsNonRoot") is not True or (pod_sc.get("runAsUser") or 0) <= 0:
        raise RunnerError("admitted sandbox Pod must enforce non-root execution", status_code=503)
    pod_seccomp = (pod_sc.get("seccompProfile") or {}).get("type")
    if pod_seccomp != "RuntimeDefault":
        raise RunnerError(
            "admitted sandbox Pod must enforce seccompProfile=RuntimeDefault", status_code=503
        )

    if not isinstance(spec.get("activeDeadlineSeconds"), int) or spec["activeDeadlineSeconds"] < 1:
        raise RunnerError("admitted sandbox Pod must set activeDeadlineSeconds", status_code=503)

    # Verify volumes: only bounded emptyDir volumes are permitted.
    for vol in spec.get("volumes") or []:
        if not isinstance(vol, Mapping):
            raise RunnerError("admitted sandbox Pod contains invalid volume entry", status_code=503)
        disallowed = set(vol.keys()) & _DISALLOWED_VOLUME_SOURCES
        if disallowed:
            raise RunnerError(
                f"admitted sandbox Pod contains forbidden volume source(s): "
                f"{', '.join(sorted(disallowed))}",
                status_code=503,
            )
        empty_dir = vol.get("emptyDir")
        if not isinstance(empty_dir, Mapping) or not empty_dir.get("sizeLimit"):
            raise RunnerError(
                f"admitted sandbox Pod volume {vol.get('name')!r} must be a sized emptyDir",
                status_code=503,
            )

    containers = list(spec.get("containers") or [])
    init_containers = list(spec.get("initContainers") or [])
    if not containers:
        raise RunnerError("admitted sandbox Pod has no containers", status_code=503)

    for container in containers + init_containers:
        cname = container.get("name", "<unknown>")
        if container.get("image") != expected_image:
            raise RunnerError(
                f"admitted container {cname!r} image mismatch: {container.get('image')!r}",
                status_code=503,
            )
        csc = container.get("securityContext") or {}
        if csc.get("allowPrivilegeEscalation") is not False:
            raise RunnerError(
                f"admitted container {cname!r} must set allowPrivilegeEscalation=false",
                status_code=503,
            )
        if csc.get("readOnlyRootFilesystem") is not True:
            raise RunnerError(
                f"admitted container {cname!r} must set readOnlyRootFilesystem=true",
                status_code=503,
            )
        if csc.get("privileged") is True:
            raise RunnerError(f"admitted container {cname!r} cannot be privileged", status_code=503)
        caps = csc.get("capabilities") or {}
        if caps.get("drop") != ["ALL"] or caps.get("add"):
            raise RunnerError(
                f"admitted container {cname!r} must drop ALL capabilities and add none",
                status_code=503,
            )
        limits = (container.get("resources") or {}).get("limits") or {}
        for required_limit in ("cpu", "memory", "ephemeral-storage"):
            if not limits.get(required_limit):
                raise RunnerError(
                    f"admitted container {cname!r} missing resource limit {required_limit!r}",
                    status_code=503,
                )

    exec_container = next((c for c in containers if c.get("name") == _EXECUTION_CONTAINER), None)
    if exec_container is None:
        raise RunnerError("admitted sandbox Pod missing execution container", status_code=503)
    inputs_mount = next(
        (m for m in exec_container.get("volumeMounts") or [] if m.get("mountPath") == _INPUTS_DIR),
        None,
    )
    if inputs_mount is None or inputs_mount.get("readOnly") is not True:
        raise RunnerError(
            "admitted execution container must mount /workspace/inputs read-only", status_code=503
        )

    return pod_uid


@dataclass(slots=True)
class _SessionPolicyRecord:
    generation: int
    profile: str
    runtime_profile: str
    image: str
    container: ContainerPolicy


class KubernetesSandboxEngine:
    """Kubernetes-native sandbox execution engine with distributed fencing (Issue #1066)."""

    def __init__(
        self,
        *,
        config: KubernetesConfig,
        k8s_client: KubernetesApiClient,
        lease_store: LeaseStore | None = None,
        profile_registry: RuntimeProfileRegistry | None = None,
        owner_id: str | None = None,
    ) -> None:
        self._config = config
        self._client = k8s_client
        self._lease_store: LeaseStore = lease_store or InMemoryLeaseStore()
        self._owner_id = (
            owner_id or f"{socket.gethostname()}-{os.getpid()}-{uuid4().hex[:8]}"
        )
        try:
            self._profile_registry = profile_registry or RuntimeProfileRegistry.load()
            self._default_runtime_profile = self._profile_registry.resolve(config.runtime_profile)
        except ProfileVerificationError as exc:
            raise RunnerError(str(exc), status_code=500) from exc
        self._sessions: dict[UUID, _SessionPolicyRecord] = {}

    @classmethod
    def from_env(
        cls,
        *,
        k8s_client: KubernetesApiClient | None = None,
        lease_store: LeaseStore | None = None,
    ) -> KubernetesSandboxEngine:
        config = KubernetesConfig.from_env()
        client = k8s_client or InClusterKubernetesClient()
        return cls(config=config, k8s_client=client, lease_store=lease_store)

    @property
    def config(self) -> KubernetesConfig:
        return self._config

    @property
    def owner_id(self) -> str:
        return self._owner_id

    @property
    def lease_store(self) -> LeaseStore:
        return self._lease_store

    # --- RuntimeClass & runtime profile verification (fail-closed) -----------

    def verify_runtime_class(self) -> dict[str, Any]:
        """Confirm configured RuntimeClass exists and uses an approved isolated handler.

        Never falls back to ``runc`` (Issue #1066 AC-N).
        """
        rc_name = self._config.runtime_class_name
        try:
            rc = self._client.get_runtime_class(rc_name)
        except KubernetesApiError as exc:
            raise RunnerError(
                f"required RuntimeClass {rc_name!r} is missing or unreachable "
                f"(status {exc.status_code}); refusing fallback to runc",
                status_code=503,
            ) from exc
        except Exception as exc:
            raise RunnerError(
                f"required RuntimeClass {rc_name!r} verification failed; "
                "refusing fallback to runc",
                status_code=503,
            ) from exc

        handler = str(rc.get("handler") or "").strip()
        allowed_handlers = RUNTIME_CLASS_HANDLERS.get(rc_name, frozenset())
        if handler in FORBIDDEN_RUNTIME_HANDLERS or (
            allowed_handlers and handler not in allowed_handlers
        ):
            raise RunnerError(
                f"RuntimeClass {rc_name!r} has unsupported handler {handler!r}; "
                "refusing execution without isolated runtime",
                status_code=503,
            )
        return rc

    def list_profiles(self) -> dict[str, object]:
        return {
            "active_runtime_profile": self._default_runtime_profile.profile_id,
            "backend": "kubernetes",
            "runtime_class": self._config.runtime_class_name,
            "provider": self._config.provider,
            "provider_capability_matrix": {
                k: dict(v) for k, v in PROVIDER_CAPABILITY_MATRIX.items()
            },
            "profiles": [
                manifest.to_summary() for manifest in self._profile_registry.list_profiles()
            ],
        }

    def verify_profile(self, profile_id: str) -> RuntimeProfileManifest:
        try:
            manifest = self._profile_registry.resolve(profile_id)
        except ProfileVerificationError as exc:
            raise RunnerError(str(exc), status_code=422) from exc
        if manifest.duckdb_external_access:
            raise RunnerError(
                f"runtime profile {manifest.profile_id!r} cannot enable DuckDB external access",
                status_code=422,
            )
        return manifest

    def _resolve_profile_and_image(
        self, requested_profile: str | None, requested_image: str | None = None
    ) -> tuple[RuntimeProfileManifest, str]:
        manifest = (
            self.verify_profile(requested_profile)
            if requested_profile
            else self._default_runtime_profile
        )
        # Resolve digest-pinned image from config mapping or configured default image.
        configured_image = (
            self._config.profile_images.get(manifest.profile_id) or self._config.image
        )
        if requested_image and requested_image != configured_image:
            # Allow matching either the exact pinned image or the manifest's image_reference
            # ONLY when the runner resolves it to its configured digest-pinned image.
            if requested_image != manifest.image_reference:
                raise RunnerError(
                    f"requested image {requested_image!r} does not match pinned profile image",
                    status_code=409,
                )
        if not _is_digest_pinned(configured_image):
            raise RunnerError(
                f"resolved image {configured_image!r} for profile {manifest.profile_id!r} "
                "is not digest-pinned",
                status_code=500,
            )
        return manifest, configured_image

    # --- Engine lifecycle API (matching DockerSandboxEngine surface) ---------

    def ready(self) -> dict[str, object]:
        rc = self.verify_runtime_class()
        return {
            "status": "ready",
            "backend": "kubernetes",
            "namespace": self._config.namespace,
            "provider": self._config.provider,
            "runtime_class": self._config.runtime_class_name,
            "runtime_handler": str(rc.get("handler") or ""),
            "runtime_profile": self._default_runtime_profile.profile_id,
            "runtime_profile_manifest_sha256": self._default_runtime_profile.manifest_sha256,
        }

    def recover_hardened_sessions(self) -> int:
        """Startup gate: verify RuntimeClass fail-closed and reconcile orphan Pods."""
        self.verify_runtime_class()
        summary = self.reconcile_orphan_pods()
        return len(summary["deleted_pods"])

    def ensure(self, session_id: UUID, request: EnsureSessionRequest) -> dict[str, object]:
        if self._lease_store.is_session_closed(session_id, request.generation):
            raise RunnerError(
                f"session {session_id} generation {request.generation} was killed "
                "and cannot be resumed",
                status_code=409,
            )
        if request.profile != "hardened":
            raise RunnerError(
                "Kubernetes sandbox backend requires the hardened execution profile",
                status_code=422,
            )
        self.verify_runtime_class()
        manifest, image = self._resolve_profile_and_image(
            request.runtime_profile, request.image
        )
        self._sessions[session_id] = _SessionPolicyRecord(
            generation=request.generation,
            profile=request.profile,
            runtime_profile=manifest.profile_id,
            image=image,
            container=request.container,
        )
        return {
            "session_id": str(session_id),
            "generation": request.generation,
            "status": "ready",
            "backend": "kubernetes",
            "namespace": self._config.namespace,
            "runtime_class": self._config.runtime_class_name,
            "image_digest": image.partition("@")[2],
            "runtime_profile": manifest.profile_id,
            "runtime_profile_manifest_sha256": manifest.manifest_sha256,
        }

    def inspect(self, session_id: UUID) -> dict[str, object]:
        record = self._sessions.get(session_id)
        leases = [
            {
                "generation": lease.key.generation,
                "execution_id": str(lease.key.execution_id),
                "fence_token": lease.fence_token,
                "owner_id": lease.owner_id,
                "pod_name": lease.pod_name,
                "pod_uid": lease.pod_uid,
                "state": str(lease.state),
                "completed": lease.completed,
            }
            for lease in self._lease_store.list_leases()
            if lease.key.session_id == session_id
        ]
        return {
            "session_id": str(session_id),
            "backend": "kubernetes",
            "namespace": self._config.namespace,
            "runtime_class": self._config.runtime_class_name,
            "generation": record.generation if record is not None else None,
            "leases": leases,
        }

    def execute_existing(
        self,
        session_id: UUID,
        request: ExecuteRequest,
        transfer: Transfer | None = None,
        *,
        now: float | None = None,
    ) -> dict[str, object]:
        """Run one fenced execution in an isolated ephemeral Kubernetes Pod."""
        if request.profile != "hardened":
            raise RunnerError(
                "Kubernetes sandbox backend requires the hardened execution profile",
                status_code=422,
            )
        if self._lease_store.is_session_closed(session_id, request.generation):
            raise RunnerError(
                f"session {session_id} generation {request.generation} was killed "
                "and cannot be resumed",
                status_code=409,
            )

        # Fail closed on missing/unsupported RuntimeClass before acquiring lease or creating Pod.
        self.verify_runtime_class()

        session_record = self._sessions.get(session_id)
        requested_profile = request.runtime_profile or (
            session_record.runtime_profile if session_record is not None else None
        )
        manifest, image = self._resolve_profile_and_image(requested_profile)

        if request.packages and (request.analytical or not manifest.allow_runtime_installs):
            raise RunnerError(
                f"runtime profile {manifest.profile_id!r} does not permit runtime package "
                "installation; use pre-baked packages in the immutable profile image",
                status_code=422,
            )

        # Idempotent replay if already published for this execution.
        existing_result = self._lease_store.get_published_result(
            session_id, request.generation, request.execution_id
        )
        if existing_result is not None:
            return existing_result

        policy = request.container or (
            session_record.container if session_record is not None else None
        )

        # Acquire distributed lease + monotonic fencing token BEFORE Pod creation (ADR-0038 §3).
        try:
            lease = self._lease_store.acquire(
                session_id,
                request.generation,
                request.execution_id,
                owner_id=self._owner_id,
                pod_name_factory=lambda fence: make_sandbox_pod_name(
                    session_id, request.generation, request.execution_id, fence
                ),
                ttl_seconds=self._config.lease_ttl_seconds,
                now=now,
            )
        except SessionKilledError as exc:
            raise RunnerError(str(exc), status_code=409) from exc
        except FenceError as exc:
            raise RunnerError(str(exc), status_code=exc.status_code) from exc

        staged_inputs = self._prepare_inputs(request, transfer)
        pod_spec = build_sandbox_pod_spec(
            config=self._config,
            pod_name=lease.pod_name,
            session_id=session_id,
            generation=request.generation,
            execution_id=request.execution_id,
            fence_token=lease.fence_token,
            owner_id=self._owner_id,
            image=image,
            runtime_profile=manifest,
            policy=policy,
            wall_clock_seconds=request.wall_clock_seconds,
            has_staged_inputs=bool(staged_inputs),
        )

        pod_uid: str | None = None
        started = time.monotonic()
        try:
            created = self._client.create_pod(self._config.namespace, pod_spec)
            created_uid = (created.get("metadata") or {}).get("uid")
            if isinstance(created_uid, str) and created_uid:
                pod_uid = created_uid

            # Mandatory admission read-back before releasing code or tenant data (ADR-0038 §2).
            admitted = self._client.get_pod(self._config.namespace, lease.pod_name)
            pod_uid = verify_admitted_pod(
                admitted, config=self._config, expected_image=image
            )

            # Bind exact Pod UID to the distributed lease under our fencing token.
            lease = self._lease_store.bind_pod_uid(lease, pod_uid, now=now)

            # Recheck active fence before staging code/data into the Pod.
            self._lease_store.assert_active_fence(lease, now=now)

            if staged_inputs:
                self._stage_inputs_in_pod(lease, staged_inputs)

            # Recheck active fence before invoking execution.
            self._lease_store.assert_active_fence(lease, now=now)

            wall_clock = float(
                pod_spec["spec"]["activeDeadlineSeconds"]
            )
            exec_outcome = self._run_code_in_pod(
                lease=lease,
                code=request.code,
                timeout_seconds=wall_clock,
            )

            duration_ms = int((time.monotonic() - started) * 1000)

            # Recheck fence BEFORE collecting/writing any artifacts (stale runner cannot write!).
            self._lease_store.assert_active_fence(lease, now=now)

            output_cap = min(
                (policy.output_bytes_cap if policy and policy.output_bytes_cap else None)
                or self._config.max_output_bytes,
                self._config.max_output_bytes,
            )
            serialized_outputs, incomplete = self._collect_outputs(
                exec_outcome.output_files, transfer=transfer, output_cap=output_cap
            )

            status = "succeeded" if exec_outcome.exit_code == 0 else "failed"
            result: dict[str, object] = {
                "status": status,
                "exit_code": exec_outcome.exit_code,
                "stdout": exec_outcome.stdout[:_MAX_STREAM_CHARS],
                "stderr": exec_outcome.stderr[:_MAX_STREAM_CHARS],
                "duration_ms": duration_ms,
                "output_files": serialized_outputs,
                "output_collection_incomplete": incomplete,
                "image_digest": image.partition("@")[2],
                "runtime_class": self._config.runtime_class_name,
                "runtime_profile": manifest.profile_id,
                "runtime_profile_manifest_sha256": manifest.manifest_sha256,
                "resolved_packages": manifest.resolved_manifest(),
                "fence_token": lease.fence_token,
                "pod_uid": pod_uid,
            }

            # Atomic fenced publication: fails with 409 if lease expired, superseded, or cancelled.
            self._lease_store.publish_result(lease, result, now=now)
            return result

        except TimeoutError:
            duration_ms = int((time.monotonic() - started) * 1000)
            timeout_result: dict[str, object] = {
                "status": "timeout",
                "exit_code": None,
                "stdout": "",
                "stderr": "execution exceeded wall-clock deadline",
                "duration_ms": duration_ms,
                "output_files": [],
                "output_collection_incomplete": False,
                "termination_reason": "sandbox_limit_wall_clock",
                "image_digest": image.partition("@")[2],
                "runtime_class": self._config.runtime_class_name,
                "runtime_profile": manifest.profile_id,
                "runtime_profile_manifest_sha256": manifest.manifest_sha256,
                "resolved_packages": manifest.resolved_manifest(),
                "fence_token": lease.fence_token,
                "pod_uid": pod_uid,
            }
            # Attempt fenced publish; if already cancelled/fenced out, discard silently & raise 409.
            try:
                self._lease_store.publish_result(lease, timeout_result, now=now)
            except FenceError as exc:
                if transfer is not None:
                    transfer.clear_outputs()
                raise RunnerError(str(exc), status_code=exc.status_code) from exc
            return timeout_result

        except FenceError as exc:
            if transfer is not None:
                transfer.clear_outputs()
            raise RunnerError(str(exc), status_code=exc.status_code) from exc

        except KubernetesApiError as exc:
            if transfer is not None:
                transfer.clear_outputs()
            raise RunnerError(
                f"Kubernetes sandbox execution error: {exc}",
                status_code=503 if exc.status_code >= 500 or exc.status_code == 404 else 409,
            ) from exc

        finally:
            if pod_uid is not None:
                self._delete_pod_pinned(lease.pod_name, pod_uid)

    def cancel(
        self,
        session_id: UUID,
        generation: int,
        execution_id: UUID,
        *,
        now: float | None = None,
    ) -> dict[str, object]:
        """Drive the persisted cancellation state machine (ADR-0038 §3, AC-3).

        ``CANCEL_REQUESTED -> TERMINATION_PENDING -> TERMINATED -> CLEANUP_CONFIRMED``.
        """
        lease = self._lease_store.request_cancel(
            session_id, generation, execution_id, now=now
        )
        if lease is None:
            return {
                "status": "cancelled",
                "state": str(CancellationState.CLEANUP_CONFIRMED),
            }
        if lease.state == CancellationState.CLEANUP_CONFIRMED:
            return {
                "status": "cancelled",
                "state": str(CancellationState.CLEANUP_CONFIRMED),
                "fence_token": lease.fence_token,
            }

        # Adopt lease if owned by another/expired worker so teardown runs under a fresh fence.
        ts = self._lease_store.now() if now is None else now
        if lease.owner_id != self._owner_id or lease.is_expired(ts):
            adopted = self._lease_store.adopt_expired(
                session_id,
                generation,
                execution_id,
                new_owner_id=self._owner_id,
                ttl_seconds=self._config.lease_ttl_seconds,
                now=ts,
            )
            if adopted is not None:
                lease = adopted

        try:
            if lease.state == CancellationState.CANCEL_REQUESTED:
                lease = self._lease_store.transition_state(
                    session_id,
                    generation,
                    execution_id,
                    CancellationState.TERMINATION_PENDING,
                    fence_token=lease.fence_token,
                    owner_id=lease.owner_id,
                    now=now,
                )

            if lease.state == CancellationState.TERMINATION_PENDING:
                self._terminate_pod_and_confirm(lease)
                lease = self._lease_store.transition_state(
                    session_id,
                    generation,
                    execution_id,
                    CancellationState.TERMINATED,
                    fence_token=lease.fence_token,
                    owner_id=lease.owner_id,
                    now=now,
                )

            if lease.state == CancellationState.TERMINATED:
                self._verify_pod_absent(lease)
                lease = self._lease_store.transition_state(
                    session_id,
                    generation,
                    execution_id,
                    CancellationState.CLEANUP_CONFIRMED,
                    fence_token=lease.fence_token,
                    owner_id=lease.owner_id,
                    now=now,
                )
        except KubernetesApiError as exc:
            self._lease_store.mark_quarantined(
                session_id,
                generation,
                execution_id,
                f"pod teardown uncertain: {exc}",
            )
            raise RunnerError(
                f"sandbox cancellation pending: could not confirm Pod termination ({exc})",
                status_code=503,
            ) from exc
        except FenceError as exc:
            raise RunnerError(str(exc), status_code=exc.status_code) from exc

        return {
            "status": "cancelled",
            "state": str(lease.state),
            "fence_token": lease.fence_token,
            "pod_uid": lease.pod_uid,
        }

    def close(
        self,
        session_id: UUID,
        generation: int | None = None,
        *,
        now: float | None = None,
    ) -> None:
        """Close a session generation and prevent stale workers from resuming it."""
        self._lease_store.mark_session_closed(session_id, generation)
        if generation is None:
            self._sessions.pop(session_id, None)
        else:
            record = self._sessions.get(session_id)
            if record is not None and record.generation <= generation:
                self._sessions.pop(session_id, None)

        # Cancel and clean up any active leases for this session/generation.
        for lease in self._lease_store.list_leases():
            if lease.key.session_id != session_id:
                continue
            if generation is not None and lease.key.generation > generation:
                continue
            if lease.state != CancellationState.CLEANUP_CONFIRMED:
                with contextlib.suppress(RunnerError):
                    self.cancel(
                        lease.key.session_id,
                        lease.key.generation,
                        lease.key.execution_id,
                        now=now,
                    )

        # Also sweep any labeled Pods belonging to this session/generation pinned by UID.
        selector = f"{_MANAGED_LABEL}=true,{_SESSION_LABEL}={session_id}"
        with contextlib.suppress(KubernetesApiError):
            for pod in self._client.list_pods(self._config.namespace, label_selector=selector):
                meta = pod.get("metadata") or {}
                labels = meta.get("labels") or {}
                pod_gen = _parse_int(labels.get(_GENERATION_LABEL))
                if generation is not None and pod_gen is not None and pod_gen > generation:
                    continue
                pod_name = str(meta.get("name") or "")
                pod_uid = meta.get("uid")
                if pod_name and isinstance(pod_uid, str) and pod_uid:
                    self._delete_pod_pinned(pod_name, pod_uid)

    def reconcile_orphan_pods(self, *, now: float | None = None) -> dict[str, list[str]]:
        """Periodic orphan Pod reconciler across runner restarts (ADR-0038 §3, AC-3).

        Inspects both durable leases and labeled Pods in ``lumen-sandboxes``:
        - Adopts expired leases under a strictly higher fencing token.
        - Deletes orphan Pods, stale-fence zombie Pods, and Pods for killed sessions
          using Kubernetes ``preconditions.uid`` so a newer generation is never harmed.
        - Preserves Pods owned by active, unexpired, current-fence leases.
        """
        ts = self._lease_store.now() if now is None else now
        deleted_pods: list[str] = []
        adopted_executions: list[str] = []
        active_preserved: list[str] = []
        quarantined: list[str] = []

        # 1. Adopt expired or cancelling durable leases.
        for lease in self._lease_store.list_leases():
            if lease.state == CancellationState.CLEANUP_CONFIRMED:
                continue
            if lease.completed and lease.result_published:
                continue
            if lease.is_expired(ts) or lease.state != CancellationState.ACTIVE:
                adopted = self._lease_store.adopt_expired(
                    lease.key.session_id,
                    lease.key.generation,
                    lease.key.execution_id,
                    new_owner_id=self._owner_id,
                    ttl_seconds=self._config.lease_ttl_seconds,
                    now=ts,
                )
                if adopted is not None:
                    adopted_executions.append(str(adopted.key.execution_id))
                    try:
                        self.cancel(
                            adopted.key.session_id,
                            adopted.key.generation,
                            adopted.key.execution_id,
                            now=ts,
                        )
                        if adopted.pod_name:
                            deleted_pods.append(adopted.pod_name)
                    except RunnerError:
                        quarantined.append(str(adopted.key.execution_id))

        # 2. Scan live labeled Pods in the dedicated sandbox namespace.
        pods = self._client.list_pods(
            self._config.namespace, label_selector=f"{_MANAGED_LABEL}=true"
        )
        for pod in pods:
            meta = pod.get("metadata") or {}
            pod_name = str(meta.get("name") or "")
            pod_uid = meta.get("uid")
            if not pod_name or not isinstance(pod_uid, str) or not pod_uid:
                continue
            labels = meta.get("labels") or {}
            session_id = _parse_uuid(labels.get(_SESSION_LABEL))
            generation = _parse_int(labels.get(_GENERATION_LABEL))
            execution_id = _parse_uuid(labels.get(_EXECUTION_LABEL))
            pod_fence = _parse_int(labels.get(_FENCE_LABEL))

            # Malformed/untracked managed Pod -> orphan, delete pinned by UID.
            if session_id is None or generation is None or execution_id is None:
                if self._delete_pod_pinned(pod_name, pod_uid):
                    deleted_pods.append(pod_name)
                continue

            # Closed/killed session -> delete pinned by UID.
            if self._lease_store.is_session_closed(session_id, generation):
                if self._delete_pod_pinned(pod_name, pod_uid):
                    deleted_pods.append(pod_name)
                continue

            lease = self._lease_store.get_lease(session_id, generation, execution_id)
            if lease is None:
                # No durable claim exists -> orphan Pod from crashed runner.
                if self._delete_pod_pinned(pod_name, pod_uid):
                    deleted_pods.append(pod_name)
                continue

            # Stale fence token or mismatched UID -> split-brain zombie Pod.
            is_stale_fence = pod_fence is None or pod_fence < lease.fence_token
            is_wrong_uid = lease.pod_uid is not None and lease.pod_uid != pod_uid
            is_terminal_lease = lease.completed or lease.state != CancellationState.ACTIVE
            if is_stale_fence or is_wrong_uid or is_terminal_lease or lease.is_expired(ts):
                if self._delete_pod_pinned(pod_name, pod_uid):
                    deleted_pods.append(pod_name)
                continue

            active_preserved.append(pod_name)

        return {
            "adopted_executions": adopted_executions,
            "deleted_pods": sorted(set(deleted_pods)),
            "active_preserved": sorted(set(active_preserved)),
            "quarantined": sorted(set(quarantined)),
        }

    # --- Internal helpers ----------------------------------------------------

    def _prepare_inputs(
        self, request: ExecuteRequest, transfer: Transfer | None
    ) -> list[tuple[str, bytes]]:
        staged: list[tuple[str, bytes]] = []
        if transfer is not None:
            for item in transfer.inputs:
                rel = relative_input_path(item.manifest.dest_path)
                item.body.seek(0)
                staged.append((rel.as_posix(), item.body.read()))
        for legacy in request.inputs:
            rel = relative_input_path(legacy.dest_path)
            try:
                raw = base64.b64decode(legacy.data_b64, validate=True)
            except Exception as exc:
                raise RunnerError("invalid base64 staged input", status_code=422) from exc
            staged.append((rel.as_posix(), raw))
        return staged

    def _stage_inputs_in_pod(
        self, lease: ExecutionLease, staged_inputs: list[tuple[str, bytes]]
    ) -> None:
        # Stage inputs into the trusted init container (control-plane exec stream, no Pod network).
        for rel_path, raw in staged_inputs:
            self._lease_store.assert_active_fence(lease)
            target = str(PurePosixPath(_INPUTS_DIR) / rel_path)
            cmd = [
                "python3",
                "-I",
                "-S",
                "-c",
                (
                    "import pathlib, sys; "
                    "p = pathlib.Path(sys.argv[1]); "
                    "p.parent.mkdir(parents=True, exist_ok=True); "
                    "p.write_bytes(sys.stdin.buffer.read())"
                ),
                target,
            ]
            res = self._client.exec_in_pod(
                self._config.namespace,
                lease.pod_name,
                container=_STAGING_INIT_CONTAINER,
                command=cmd,
                stdin_data=raw,
                timeout_seconds=15.0,
            )
            if res.exit_code != 0:
                raise RunnerError(
                    f"failed to stage input {rel_path!r} in sandbox Pod", status_code=500
                )

    def _run_code_in_pod(
        self, *, lease: ExecutionLease, code: str, timeout_seconds: float
    ) -> PodExecResult:
        # Launch user script via isolated interpreter + DuckDB lockdown wrapper (MODEL_LAUNCH).
        cmd = [
            "python3",
            "-I",
            "-c",
            (
                "import pathlib, runpy, sys\n"
                "script = pathlib.Path('/workspace/work/main.py')\n"
                "script.parent.mkdir(parents=True, exist_ok=True)\n"
                "script.write_text(sys.stdin.read(), encoding='utf-8')\n"
                "sys.argv = ['launch', str(script), 'hardened']\n"
                + MODEL_LAUNCH
            ),
        ]
        return self._client.exec_in_pod(
            self._config.namespace,
            lease.pod_name,
            container=_EXECUTION_CONTAINER,
            command=cmd,
            stdin_data=code.encode("utf-8"),
            timeout_seconds=timeout_seconds,
        )

    def _collect_outputs(
        self,
        raw_outputs: tuple[dict[str, object], ...],
        *,
        transfer: Transfer | None,
        output_cap: int,
    ) -> tuple[list[dict[str, object]], bool]:
        collected: list[dict[str, object]] = []
        incomplete = False
        used_bytes = 0
        for idx, entry in enumerate(raw_outputs):
            if idx >= _MAX_OUTPUT_FILES:
                incomplete = True
                break
            filename = str(entry.get("filename") or "")
            if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
                incomplete = True
                continue
            raw_bytes = entry.get("data")
            if not isinstance(raw_bytes, bytes | bytearray):
                incomplete = True
                continue
            data = bytes(raw_bytes)
            if used_bytes + len(data) > output_cap:
                incomplete = True
                break
            used_bytes += len(data)
            content_type = str(
                entry.get("content_type")
                or mimetypes.guess_type(filename)[0]
                or "application/octet-stream"
            )
            if transfer is not None:
                spool = io.BytesIO(data)
                transfer.outputs.append(
                    OutputFile(
                        filename=filename,
                        content_type=content_type,
                        size=len(data),
                        sha256=hashlib.sha256(data).hexdigest(),
                        body=spool,
                    )
                )
            else:
                collected.append(
                    {
                        "filename": filename,
                        "content_type": content_type,
                        "data_b64": base64.b64encode(data).decode("ascii"),
                    }
                )
        return collected, incomplete

    def _delete_pod_pinned(self, pod_name: str, pod_uid: str) -> bool:
        """Delete a Pod using Kubernetes ``preconditions.uid`` so newer Pods are never deleted."""
        try:
            self._client.delete_pod(
                self._config.namespace,
                pod_name,
                uid=pod_uid,
                grace_period_seconds=0,
            )
            return True
        except KubernetesApiError as exc:
            if exc.status_code in (404, 412):
                # 404 = already deleted; 412 = UID precondition failed (different Pod generation).
                return False
            raise

    def _terminate_pod_and_confirm(self, lease: ExecutionLease) -> None:
        if lease.pod_uid is None:
            # Pod was never admitted (or failed before UID binding); check if name exists.
            try:
                pod = self._client.get_pod(self._config.namespace, lease.pod_name)
            except KubernetesApiError as exc:
                if exc.status_code == 404:
                    return
                raise
            uid = (pod.get("metadata") or {}).get("uid")
            if isinstance(uid, str) and uid:
                self._client.delete_pod(
                    self._config.namespace, lease.pod_name, uid=uid, grace_period_seconds=0
                )
            return

        try:
            self._client.delete_pod(
                self._config.namespace,
                lease.pod_name,
                uid=lease.pod_uid,
                grace_period_seconds=0,
            )
        except KubernetesApiError as exc:
            if exc.status_code not in (404, 412):
                raise

    def _verify_pod_absent(self, lease: ExecutionLease) -> None:
        try:
            pod = self._client.get_pod(self._config.namespace, lease.pod_name)
        except KubernetesApiError as exc:
            if exc.status_code == 404:
                return
            raise
        current_uid = (pod.get("metadata") or {}).get("uid")
        if lease.pod_uid is not None and current_uid != lease.pod_uid:
            # A different UID exists; our fenced Pod is confirmed gone.
            return
        phase = str((pod.get("status") or {}).get("phase") or "")
        if phase in ("Succeeded", "Failed"):
            return
        raise KubernetesApiError(
            f"Pod {lease.pod_name!r} (uid={lease.pod_uid!r}) still present in phase {phase!r}",
            status_code=503,
            reason="TerminationIncomplete",
        )


def _parse_uuid(raw: object) -> UUID | None:
    if not isinstance(raw, str):
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


def _parse_int(raw: object) -> int | None:
    if not isinstance(raw, str):
        return None
    try:
        return int(raw)
    except ValueError:
        return None
