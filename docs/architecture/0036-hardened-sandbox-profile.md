# ADR-0036 — Hardened sandbox execution profile

- **Status** Proposed
- **Issue** [#1040](https://github.com/k-sandhu/lumen-copilot/issues/1040)
- **Builds on** [ADR-0013](0013-code-execution-sandbox.md), [ADR-0020](0020-reusable-root-sandbox-sessions.md), [ADR-0029](0029-bounded-sandbox-sessions.md) and [spec 0028](../specs/0028-cancellation-lifecycle.md)

## Deployment

`SANDBOX_PROFILE=compatibility` retains the existing reusable execution mode
and is the default. Code execution and the existing tool and tenant controls
stay off by default. `SANDBOX_PROFILE=hardened` is an explicit deployment
choice. The API, worker and runner must agree before creating or executing a
session. The hardened request uses an explicit field in the private runner
protocol. An older runner refuses the unknown field, and a current runner
refuses a profile mismatch. Public API and authorization rules stay in force.

The hardened runner uses its own service token and dedicated Docker client
certificate. Its only Docker transport is a designated remote Linux daemon
over verified mutual TLS. An explicit daemon ID and a dedicated execution
label identify the intended host. The runner checks the daemon identity,
`runsc` registration and required CPU, memory and process-limit support.
It verifies the preloaded digest and image configuration without fetching
from a registry. An authenticated readiness check reports the selected
profile and fails when any required check fails. The runner also checks
readiness before creating or executing a hardened session. Host credentials,
locations and detailed daemon errors stay out of the response.

The operator supplies one runner for the dedicated daemon and ensures that
only the outgoing owner's containers remain when replacing the runner.
The daemon ID, labels and TLS identity bind the runner to the declared
boundary. Physical host placement, firewall rules and access to the daemon
and execution image are controlled by the operator. Use a runner-only link
to the daemon. Keep the daemon socket and its client key outside the API,
worker and execution containers. The default local Compose runner and its
optional Docker socket path retain their existing compatibility use.

## Container and data handling

A hardened session uses the pinned image, `runsc`, uid/gid 1000, no network,
a read-only base filesystem, all capabilities dropped and no new privileges.
The one writable mount is an anonymous, bounded tmpfs-backed local volume.
The runner verifies the actual runtime, image, user, namespace, mount and
resource settings before use. Missing or weaker settings refuse execution.
Caps cover CPU, memory, processes, deadline and retained output. No host path,
device, port or Docker socket is mounted into the execution container. The
base image and explicit runtime settings supply a curated environment.

Hardened runs use the reviewed packages in the pinned execution image.
Requests for packages still pass tenant deny checks, including [#938](https://github.com/k-sandhu/lumen-copilot/issues/938).
The backend denies package installations in hardened mode and the runner
independently rejects any installation request. A version change requires
a new reviewed image digest and corresponding package manifest. The package
policy governs admission of declared package requirements. Code can import
packages already present in the selected image.

The application continues to check source, artifact, session and approval
permissions. Only the copied input bytes cross the runner boundary. In
hardened mode the runner stages code and inputs without granting ownership
of the staging directories to model-authored code. The workload has a writable
working directory and a separate run output directory under the bounded
volume. Output collection retains complete bounded files and filters archive
entries through the existing artifact collector.

## Recovery and evidence

The usual deadline and cancellation paths remove the container and its
anonymous workspace and retain admission until the kill is confirmed.
Run-start audit events record the selected profile, runtime and execution
image alongside the existing generation and package metadata.
[Spec 0028](../specs/0028-cancellation-lifecycle.md) covers a second
cancellation while handing cleanup back to the producer
([#837](https://github.com/k-sandhu/lumen-copilot/issues/837)). The strict
runner reaps its hardened containers at startup before accepting work.
A restarted runner begins with empty reusable workspaces. This reaps
execution processes and scratch. Existing application admission and audit
mechanisms continue to govern run records and leases.

Verify both profiles and profile mismatch, identity and runtime failures,
launch and reuse inspection, package denial, bounded artifact transport,
deadline and repeat cleanup. Record synthetic cold and warm elapsed time,
concurrency and enforced resource limits. Report real daemon and gVisor
results only if a dedicated approved host is available. Model and customer
data are excluded from the verification.

References. [Docker daemon authentication](https://docs.docker.com/engine/security/protect-access/) and [gVisor with Docker](https://gvisor.dev/docs/user_guide/quick_start/docker/).
