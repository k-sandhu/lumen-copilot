# Hardened Kubernetes Sandbox Overlay (`lumen-sandboxes`)

Kustomize overlay implementing [ADR-0038](../../../../../docs/architecture/0038-kubernetes-sandbox-and-binary-staging.md) and Issue #1066 for running isolated Lumen Copilot code-execution Pods without a Docker socket.

## Provider Capability Matrix

Per ADR-0038 §2 and Issue #1066 AC-4, Lumen **never claims unverified parity** across managed Kubernetes providers:

| Provider | Candidate RuntimeClass | Handler | Status | Activation Gate |
| --- | --- | --- | --- | --- |
| **GKE** (Standard + GKE Sandbox on COS) | `gvisor` | `gvisor` | `supported_initial` | Initial overlay target. Remains disabled (`replicas: 0`) until operator canary verifies RuntimeClass admission, NetworkPolicy enforcement, IMDS denial, and kubelet PID limits. |
| **AKS** (Azure Linux Pod Sandboxing) | `kata-vm-isolation` / `kata` | `kata-vm-isolation` | `planned_unverified` | Follow-up overlay required after AKS-specific cluster version, CNI, read-only mount, PID, and VM overhead conformance passes (v2 preview excluded). |
| **EKS** (Managed EC2 nodes) | _none enrolled_ | _none_ | `unsupported_unverified` | Disabled until an explicit EC2 node + isolated runtime + enforcing CNI combination passes conformance. **EKS Fargate is excluded** because VPC CNI NetworkPolicy does not apply to Fargate Pods. |

## Security Invariants Enforced

1. **Dedicated restricted namespace (`lumen-sandboxes`)** with `pod-security.kubernetes.io/enforce: restricted`.
2. **Explicit `RuntimeClass` isolation** (`gvisor`, `kata`): the runner fails closed at startup, readiness, and admission if the configured `RuntimeClass` is missing or resolves to `runc`.
3. **Zero-network execution Pods (`network-policies.yaml`)**: default-deny `Ingress` and `Egress` (`ingress: []`, `egress: []`) blocking internet egress, DNS, RFC-1918, Kubernetes API server, Lumen data services, and cloud IMDS (`169.254.169.254`, `169.254.170.2`, `fd00:ec2::254`).
4. **Least-privilege namespace RBAC (`rbac.yaml`)**: `Role` + `RoleBinding` scoped strictly to `lumen-sandboxes` (never a `ClusterRole`, zero access to `secrets`, `nodes`, or `pods/ephemeralcontainers`). Execution Pods run under `lumen-sandbox-exec` with `automountServiceAccountToken: false` and zero Roles.
5. **Hard quotas (`quotas.yaml`)**: `ResourceQuota` + `LimitRange` capping pods, CPU, memory, ephemeral storage, and forbidding PVCs, Services, LoadBalancers, NodePorts, and Secrets in `lumen-sandboxes`.
6. **Distributed fencing & orphan reconciliation**: monotonic fencing tokens per execution, UID-preconditioned Pod deletion, explicit `CANCEL_REQUESTED -> TERMINATION_PENDING -> TERMINATED -> CLEANUP_CONFIRMED` state machine, and periodic orphan Pod reconciliation.

## Offline Verification

```powershell
python -m unittest discover -s tests -p "test_k8s_sandbox_manifests.py" -v
pytest tests/test_k8s_sandbox_manifests.py
```

And for the Kubernetes runner backend tests:

```powershell
Push-Location sandbox_runner
uv run --locked --extra dev ruff check lumen_sandbox_runner tests
uv run --locked --extra dev pytest tests/test_k8s_backend.py
Pop-Location
```
