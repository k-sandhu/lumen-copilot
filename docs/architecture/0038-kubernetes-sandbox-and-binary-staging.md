# ADR-0038 — Kubernetes sandbox execution and binary staging

- **Status** Proposed for independent review
- **Date** 2026-12-11
- **Issue** [#1054](https://github.com/k-sandhu/lumen-copilot/issues/1054), part of [#1050](https://github.com/k-sandhu/lumen-copilot/issues/1050)
- **Builds on** [ADR-0013](0013-code-execution-sandbox.md), [ADR-0020](0020-reusable-root-sandbox-sessions.md), [ADR-0029](0029-bounded-sandbox-sessions.md), [ADR-0034](0034-portable-managed-kubernetes.md), [spec 0004](../specs/0004-security-and-domain-invariants.md), and [spec 0028](../specs/0028-cancellation-lifecycle.md)

## 1. Execution profiles

Keep two execution profiles. Make the choice explicit in the authorized
execution plan and fix it for that execution. The controller records the
requested profile, selected runtime and actual image digest. It refuses an
unsupported combination before delivering code or data.

| Profile | Lifetime | Packages and data | Initial backend |
| --- | --- | --- | --- |
| Reusable interactive | One environment per authorized owner, chat and session generation. Preserve bounded writable scratch across turns in that generation. | Keep the governed interactive package path and ordinary authorized inputs. Track the flattened lineage roots of every input admitted during the generation. | Existing Docker runner under ADR-0020/0029. |
| Hardened analytical | A new environment and workspace for each execution. Confirm teardown before declaring cleanup complete. | Pinned curated image with no execution-time package downloads. Use immutable read-only input mounts. Permit sensitive DB-derived inputs only after current source authorization, `sandbox_compute` policy and applicable approval succeed. | Fresh execution on the hardened Docker boundary or a conformance-qualified Kubernetes backend. The first Kubernetes lane is GKE. |

The opt-in Docker hardening in [#1040](https://github.com/k-sandhu/lumen-copilot/issues/1040)
is a deployment posture for its existing reusable sessions. Its operator
enrollment, non-root launch, pinned image, bounded workspace, readiness and
no-download rules are prerequisites for analytical execution on Docker.
Analytical mode additionally requires a new container and volumes for every
execution, immutable input mounts and the per-run data and cleanup controls
in this ADR. No existing reusable session qualifies automatically.

Every runner-controlled Python invocation inside a reusable environment uses
interpreter isolated mode, including `python -I -m pip`. The runner supplies
a controlled working directory and configuration for provisioning, with pip
isolated mode and an image whose global and site package configuration was
reviewed. Verify that execution loads approved installed packages while the
subsequent runner-controlled operations stay isolated from workspace startup
hooks. Keep package installs separate from input staging. The typed
analytical profile enforces a non-root runtime and a genuinely read-only
input mount independently of application file modes. [Python isolated mode](https://docs.python.org/3.12/using/cmdline.html#cmdoption-I) and [pip isolated mode](https://pip.pypa.io/en/stable/cli/pip/).

Start the Kubernetes backend with analytical Pods under the namespace's
restricted admission policy. Reusable contained-root sessions remain on the
explicit Docker backend. Before enabling reusable sessions on Kubernetes,
the implementation must preserve their approved working semantics within
the restricted namespace. A caller never receives an automatic retry on a
different backend or runtime.

## 2. Kubernetes orchestration and runtime isolation

`backend/app/sandbox/` remains the domain boundary. Authorize sessions and
inputs at the application boundary and keep Kubernetes resources, Pod IDs,
exec transports and provider details inside the runner. Use **bare Pods**
for the first driver. A Lumen execution owns one Pod and its scratch. The
durable runner controller owns lifecycle, deadlines and recovery. A workload
controller that automatically recreates Pods would interfere with single
execution ownership. The upstream Agent Sandbox CRDs are candidates for a
later review after their controller scope, recovery behavior and pool reuse
can be verified with the same conformance suite. [Kubernetes Agent Sandbox project](https://github.com/kubernetes-sigs/agent-sandbox).

Platform operators prepare `lumen-sandboxes`, restricted Pod Security
admission and additional namespace validation for the exact policy below.
Use dedicated tainted Linux node capacity and bounded quotas with required
node affinity to the reviewed pool. Tolerations alone do not select it. The
operator's profile inventory binds cluster, node pool, network provider,
RuntimeClass, pinned images and last verified readiness evidence. The
runner stays on separate control-plane capacity and owns a dedicated
service account. Bind a namespace `Role` for Pod create/read/watch/delete
and the named exec subresource used by the staging protocol. Verify the
minimum streaming verb for the chosen protocol and client. No `ClusterRole`,
access to nodes or credentials, `pods/ephemeralcontainers`, or Pod
updates outside the approved lifecycle. The operator inspects cluster-scoped
runtime and node facts independently. The runner can read back its admitted
Pod and require the expected runtime and scheduling fields. [Kubernetes RBAC](https://kubernetes.io/docs/reference/access-authn-authz/rbac/) and [RuntimeClass](https://kubernetes.io/docs/concepts/containers/runtime-class/).

The execution Pods have `automountServiceAccountToken: false`,
`enableServiceLinks: false`, `restartPolicy: Never`, non-root execution, read-only roots,
`allowPrivilegeEscalation: false`, all capabilities dropped, an approved
seccomp baseline and no host namespaces, host paths, devices or Docker
socket. Admission rejects projected identities, secret-backed mounts,
credential injection and unreviewed containers. Permit only declared sized
scratch volumes and approved digest-pinned images. Supply CPU/memory
limits and ephemeral-storage quota. The runner's absolute deadline covers
queueing, staging, execution, collection and shutdown. The Pod's
`activeDeadlineSeconds` supplies an independent runtime cutoff. A supported profile must
also demonstrate hard PID and output limits. Kubernetes PID limits are a
node-level kubelet capability, so enrollment and a runtime probe must prove
the required process control. Plan for RuntimeClass overhead in quota and
scheduling. [Pod Security Standards](https://kubernetes.io/docs/concepts/security/pod-security-standards/) and [PID limiting](https://kubernetes.io/docs/concepts/policy/pid-limiting/).

Enforce default deny for ingress and egress on every sandbox Pod, including
DNS. A network policy declaration requires an enforcing CNI. Test cluster
services, control plane addresses, node-local routes, cloud metadata and
external addresses from a synthetic Pod. Cover every enabled IP family.
Use the node and cloud network boundaries to cover paths the CNI cannot
enforce, and reject enrollment if an essential denial cannot be verified.
The worker, runner and object gateway communicate on their separate private
paths. The sandbox has no network allowance for staging, dependency
resolution or cleanup. [Kubernetes NetworkPolicy](https://kubernetes.io/docs/concepts/services-networking/network-policies/).

### Provider enrollment

| Provider | Candidate and limits | Activation |
| --- | --- | --- |
| GKE | Start on GKE Standard with GKE Sandbox and `RuntimeClass: gvisor` on an eligible Container-Optimized OS pool. gVisor provides a user-space kernel boundary. GKE also documents separate microVM offerings with different prerequisites. | Deliver this overlay first in #1066. Verify the exact GKE configuration and runtime with an operator canary. Default disabled until it passes. [GKE Sandbox](https://docs.cloud.google.com/kubernetes-engine/docs/concepts/sandbox-pods). |
| AKS | Evaluate the generally available `kata-vm-isolation` class on an eligible Azure Linux pool. Kata uses a separate guest kernel. Its resource overhead, supported node configurations and storage behavior differ from GKE. The separately documented v2 preview is outside the initial profile. | A follow-up overlay needs AKS-specific cluster version, runtime, CNI, mount, PID and resource conformance. [AKS Pod sandboxing](https://learn.microsoft.com/azure/aks/use-pod-sandboxing) and [AKS resource considerations](https://learn.microsoft.com/azure/aks/considerations-pod-sandboxing). |
| EKS | Standard EC2 nodes need an explicit verified isolated-runtime capability. AWS documents a compute boundary per Fargate Pod, and its VPC CNI NetworkPolicy support excludes Fargate. This ADR does not enroll Fargate or infer gVisor, Kata or security-control parity from the EKS product name. | Keep disabled until a concrete node/runtime/CNI combination passes the same conformance requirements. [EKS Fargate](https://docs.aws.amazon.com/eks/latest/userguide/fargate.html) and [EKS network policy limits](https://docs.aws.amazon.com/eks/latest/userguide/cni-network-policy.html). |

Before marking readiness, verify the approved RuntimeClass exists, the
reviewed node pool implements its handler, and an admitted synthetic Pod
shows the expected isolation and resource behavior. A missing handler,
unsupported class, unexpected admission mutation, incorrect network
enforcement or unavailable evidence leaves the profile unavailable. Check
the final Pod configuration before releasing staged code. A local Docker
round trip or an offline manifest render establishes only the scoped
controls it exercised.

## 3. Multi-replica leases, cancellation and recovery

Keep the source of truth in Postgres with tenant-scoped execution records.
Use an expiring execution lease and a monotonically increasing fencing
token allocated by a conditional transaction. Lease keys identify the
tenant, execution and, where applicable, the session generation. Preserve
the existing tenant runtime and concurrency quotas. Process-local mutexes
and caches may improve performance. They carry no mutation or completion
authority.

Each lease claim binds the fence to the exact Pod UID and a name unique to
the execution attempt. Record the name before creating the Pod. Dispatch
outbox entries transactionally and recheck the fence before each side
effect. Pin delete requests to the recorded UID using Kubernetes
preconditions. A stale worker gets no authority to start an execution,
publish a result, advance the run, settle reservations or delete another
generation. A Kubernetes operation and a database update cannot commit
together. Make every attempt use a distinct Pod identity and reconcile
failed or uncertain operations through the current owner. Do not schedule a
replacement for a live older attempt before it is confirmed stopped or
independently fenced at the host.

Cancellation uses the following persisted, compare-and-set transitions.

| State | Evidence and actions |
| --- | --- |
| `CANCEL_REQUESTED` | Persist the request and block result publication. Repeated Stop attaches to the same execution. |
| `TERMINATION_PENDING` | The current owner attempts termination of the exact Pod UID and retries only that attempt. Keep quota ownership while the outcome is uncertain. |
| `TERMINATED` | The runtime reports execution stopped, or a verified platform fence guarantees that this Pod UID can no longer execute. An unavailable node or missing Pod object alone is insufficient. |
| `CLEANUP_CONFIRMED` | Verify the Pod and storage cleanup, discard unpublished staged results, and commit terminal metadata, cancellation audit, settlement and release exactly once. Then acknowledge Stop. |

Treat an expired lease as a signal to reconcile. A periodic reconciler
reads both durable claims and labeled Pods within the dedicated namespace,
adopts stale claims under a new fence, and repairs or removes only the
exact owned object. Persist uncertainty and quarantine an unreachable node
when teardown cannot be established. The owner-facing cancellation request
may time out and return retryable 503 while cleanup remains pending.
Use a terminal transaction plus an outbox to make repeated observations
and duplicate delivery safe. Kubernetes force deletion can remove the API
object before the node confirms process termination. [Kubernetes Pod termination](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/).

## 4. Binary object references and controlled transfer

Extend the existing private `SandboxRunner` seam in [#1060](https://github.com/k-sandhu/lumen-copilot/issues/1060).
Keep binary bytes off the JSON request and response. The v1 binary envelope
is metadata bound to the authorized execution and fence.

| Record | Required fields and checks |
| --- | --- |
| Execution input | Authorized opaque object/revision ref, immutable object version, media type, byte length, SHA-256, normalized path relative to the input mount and permitted lineage roots. Bind tenant, actor, execution, session generation and fence server-side. |
| Collected output | Execution and fence, normalized filename, declared type, validated length and hash, and opaque provisional artifact reference. Count and bound all outputs together. |
| Publication | Server-owned artifact/revision ID, code run, admitted lineage roots, current authorization and cleanup evidence. A workload manifest is a proposal. Server-assigned IDs and evidence links cannot come from code. |

On ingress, resolve the opaque ref on the trusted side, recheck tenant,
object/version, full parent lineage and data-use policy, and open a
short-lived object-reader capability for this execution only. Treat length,
hash and provenance as checks, not authorization. Use bounded chunks,
per-object and aggregate limits, backpressure and an absolute deadline.
Reject expired, modified, cross-scope or revoked references before
releasing code. Cap memory independently of input object size, including
concurrent transfers and parser error paths.

The runner resolves and transfers bytes outside the sandbox's network
boundary. On Kubernetes, a bounded binary exec stream writes to a trusted
staging process in an init container. This process has no object-store
credentials or general egress. The execution container sees only its
read-only input volume and approved metadata. A trusted supervisor can
hold the Pod through bounded egress streaming after the workload exits.
The Docker analogue seeds a runner-owned volume through a trusted staging
container, attaches that volume read-only to the non-root workload, then
reaps it using the same execution identity. Keep writable workspace and
output mounts distinct from inputs. Confirm the actual filesystem denies
chmod and writes from the workload. DNS or object-store egress for a
staging container in the same Pod would also weaken the Pod boundary, so
use control-plane streams for both directions. [Kubernetes NetworkPolicy](https://kubernetes.io/docs/concepts/services-networking/network-policies/).

On egress, enforce regular files, path confinement, allowlisted types,
per-file and aggregate limits and a maximum file count. Stream bytes into
provisional object storage with the active fence. Verify type, count,
length and hashes and recheck policy before an atomic publication step
through the existing artifact service. Erase partial or stale uploads
through the artifact reaper. Never put database or object-store credentials,
presigned URLs, access tokens or storage keys into Pod env, args, logs,
mounted files or tool output. Record content-free control outcomes and
transfer metrics. [#1068](https://github.com/k-sandhu/lumen-copilot/issues/1068)
will bind governed SQL references and typed derived datasets to this
transfer. A derived object carries every admitted parent root and inherits
the obligation to recheck those parents on later reads. Reusable runs also
include the roots accumulated by their session generation.

Large input and output transfers require this protocol. A backend that
cannot negotiate or enforce it refuses that workload. Keep the small
existing internal wire path only for explicitly supported compatibility
calls during migration, with a byte cap. An analytical execution never
downgrades to base64/JSON transfer.

## 5. Package provenance and startup performance

[Issue #1067](https://github.com/k-sandhu/lumen-copilot/issues/1067) builds
the curated analytical image with a digest-pinned base, a reviewed
hash-locked wheel closure and SBOM. Include the approved scientific, Arrow,
Parquet and DuckDB stack. Disable DuckDB external access in the governed
analytical entry point. Use no runtime package downloads. Admit only
declared image packages and enforce tenant deny rules during requirement
admission. Pin the actual executed image by digest and record the profile,
image and resolved manifest in the run and audit.

For interactive installs, resolve the request against a curated finite
lockfile on a dedicated verified package service or builder, outside the
engine-holding runner and outside the app's data path. Match Python
version, ABI, platform and normalized distribution names. Check the whole
resolved closure against the tenant policy, including legacy versioned
denials from [#938](https://github.com/k-sandhu/lumen-copilot/issues/938).
Verify SHA-256 on all wheels, including dependencies. Generate a complete
requirements file with exact pins and hashes and install offline with
`--require-hashes` and wheel-only resolution. A missing lock entry,
unknown distribution, denied dependency, unhashed artifact or digest
mismatch fails before staging. Do not append model-provided unpinned
arguments to the generated requirements file. After migration the runner
has no public-index resolution path. [pip secure installs](https://pip.pypa.io/en/stable/topics/secure-installs/).

Reject live RAM, VM or session filesystem snapshots. A prior execution may
contain tenant bytes or permissions that have since been revoked. Artifact
lineage and access checks do not make a memory snapshot safe to resume.
Measure cold execution first. Consider warm pools only if measured cold
P95 misses a product-approved target. Warm capacity must be pristine,
digest-pinned, empty of tenant data and assigned to a single execution.
Destroy each claimed member after use and test assignment fencing and
cleanup before enabling the optimization.

## Conformance and delivery

| Area | Required evidence before enabling a profile |
| --- | --- |
| Execution and isolation | Assert Pod and RBAC shape offline. On the target provider, confirm admission read-back, actual runtime and UID, dedicated capacity, resource and PID bounds, no writable base or input mount, and no access to DNS, node metadata, cluster API or Lumen services. Missing or altered RuntimeClass refuses execution. |
| Ownership and teardown | Race two runner replicas across lease expiry, duplicate requests, cancellation, network loss, restart and delayed result delivery. Assert stale fences cannot publish, settle quota or delete a newer UID. Block acknowledgement until termination and workspace cleanup are confirmed. Confirm teardown by read-back. |
| Transfer and authorization | Round trip fresh synthetic Parquet, CSV and XLSX under the binary envelope, including representative 25–32 MiB input transfers. Exercise maximum payload, truncation, corrupt bytes, revoked parent, path or output policy violation and expired fence. Measure worker and runner peak memory under concurrent transfers. Verify zero leftover provisional blobs and no credentials in the workload. |
| Package policy and reproducibility | Verify allowed offline closure and pinned digests. Reject missing/hash-mismatched wheels and denied transitive packages. Exercise consecutive interactive turns with untrusted workspace startup files and verify controlled provisioning cannot load them. Confirm fresh analytical workspaces and no runtime install attempt. |
| Performance | Measure cold/warm timing distributions, error and cancellation latency, concurrency, memory and resource use on isolated synthetic data. Record profile, runtime, node type and workload. Treat offline and Docker measurements as separate evidence from a managed runtime deployment. |

This ADR resolves the design gap in ADR-0034 and the package provenance
design in ADR-0013. [#1060](https://github.com/k-sandhu/lumen-copilot/issues/1060)
owns interpreter and staging controls and the binary seam.
[#1066](https://github.com/k-sandhu/lumen-copilot/issues/1066) owns the runner,
GKE rollout and distributed lifecycle.
[#1067](https://github.com/k-sandhu/lumen-copilot/issues/1067) owns the curated
profiles and wheel closure. [#1068](https://github.com/k-sandhu/lumen-copilot/issues/1068)
owns governed SQL-to-Python handoff. No cluster, image, warm pool or
production feature is provisioned by this ADR.
