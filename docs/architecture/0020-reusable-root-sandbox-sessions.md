# 20. Reusable root-capable Python sandbox sessions

> **Amendment proposed in [ADR-0029](0029-bounded-sandbox-sessions.md)** (#589): bounded sessions by default, reversing this ADR's unbounded resource posture.

- **Status:** Accepted *(human sponsor direction, 2026-07-18; issue [#457](https://github.com/k-sandhu/lumen-copilot/issues/457))*
- **Date:** 2026-07-18
- **Supersedes in part:** [ADR-0013](0013-code-execution-sandbox.md) — replaces fresh-container-per-run, non-root, read-only-rootfs, per-run resource caps, and automatic wall-clock expiry for interactive `run_python` execution. The dedicated runner boundary, tenant/owner scoping, audit, artifact capture, no host mounts/socket/secrets, and production gVisor posture remain in force.
- **Builds on:** [ADR-0004](0004-architecture-boundaries-and-adapters.md), [ADR-0006](0006-contract-first-parallel-implementation.md), [spec 0004](../specs/0004-security-and-domain-invariants.md), and story E15-7.

## Context

ADR-0013 deliberately chose a fresh, tightly capped, non-root container for every
code run. That model contains residue well, but it prevents an assistant from building
an analysis environment over multiple turns: a package installed in one run, a file
created for a later step, or a cached intermediate result disappears immediately.

Issue #457 changes the product requirement: one isolated Python environment belongs to
one chat session and is reused until the user resets it, closes it, or deletes the chat.
The model runs as root **inside that isolated container** so approved packages can be
installed into the mutable environment. This intentionally trades the original
resource-abuse posture for interactive flexibility: v1 has no automatic execution or
idle timeout and no per-run CPU, memory, PID, or daily-runtime limit. (Collected
**output** is the one bounded quantity — see §4 — because it is consumed by the shared
runner rather than by the run.)

Root plus direct network access would let model-authored code bypass domain allowlists,
scan internal services, or exfiltrate staged tenant data. Root therefore does not imply
network authority. Package acquisition is a separate, governed operation: the runner
downloads only package specs admitted by the tenant policy, copies the wheels into the
offline sandbox, and performs the install there as root.

## Decision

### 1. Identity and lifecycle

- A durable `sandbox_sessions` row is keyed by `(tenant_id, chat_session_id)` and also
  carries `owner_id`, `generation`, lifecycle status, image digest, and timestamps.
- Its UUID is the runner session key. The runner labels the container with the opaque
  session UUID and generation; it never receives tenant/user IDs or credentials.
- Repeated `run_python` calls in the same chat use the same active generation. Different
  chats, users, and tenants never share a row or container.
- The chat tool creates and commits the queued `code_runs` row in a short transaction
  independent of the answer transaction. It commits the sandbox identity and `running`
  transition before the unbounded runner call, then ends that transaction so no pooled
  database connection remains checked out while model-authored code executes. Terminal
  state is written in a new tenant-bound transaction. This makes an active run visible
  to concurrent cancel/reset requests without exposing a partially persisted answer.
- `POST /chat/sessions/{id}/sandbox/reset` destroys the current container, increments
  the generation, and creates a clean replacement. `DELETE .../sandbox` closes it.
  Deleting the parent chat attempts to close the sandbox before the database row is
  removed. A transient runner outage is logged and deletion continues; the database
  cascade removes the lifecycle row and the isolated, labelled container is left for
  later operator/janitor reaping rather than blocking deletion of user data.
- If replacement creation fails after teardown, the advanced generation is committed
  as `error` rather than falsely restoring the old generation. The next reset/use
  advances again and creates a clean recovery generation.
- There is no automatic idle expiry. A runner restart rediscovers live containers by
  labels. Explicit reset/close/cancel is the only normal teardown.
- Executions within one session serialize in the runner. Different sessions may run in
  parallel. Database compare-and-set transitions make duplicate task delivery and a
  cancel/completion race idempotent: the first terminal state wins. Lifecycle
  generation changes are optimistic and reject a stale concurrent reset/close.

### 2. Root is contained, not host authority

The session container is writable and executes as UID 0, but it receives:

- no host bind mounts;
- no Docker/container-engine socket;
- no application source, database/object-store credentials, or host environment;
- no Linux capabilities (`cap-drop ALL`) and `no-new-privileges`;
- no network interface for model-authored execution;
- only explicit read-only input bytes staged through the runner API.

The Docker baseline remains suitable only for local development. When sandbox execution
is enabled outside `ENVIRONMENT=local`, configuration must require gVisor (`runsc`). A
future microVM runner may implement the same session protocol without changing callers.

**Amendment ([#508](https://github.com/k-sandhu/lumen-copilot/issues/508), 2026-08-04)
— the trust boundary AROUND the runner, not only inside the session container.**

Everything above describes what the *session* container is denied. It said nothing about
who may command the runner, and the answer was: anything on the compose network. The
runner holds the Docker socket — host-root-equivalent authority — and its internal API
had no authentication, so an SSRF in the backend or one compromised sibling container
could `PUT /sessions/<uuid>` and have the socket holder execute arbitrary code. Every
containment property in this section is downstream of that call, so none of them
constrained an attacker who could make it.

Two independent controls now stand between a caller and the socket, because either alone
is one mistake away from nothing:

- **Authentication.** Every capability endpoint requires a shared secret
  (`SANDBOX_RUNNER_TOKEN`, `X-Lumen-Runner-Token`), declared as a router-level
  dependency so a newly added route is authenticated by construction. The runner
  **refuses to start** without one configured, and the API/worker refuse to start with
  `SANDBOX_ENABLED=true` and no token — including in local development, because the
  socket is equally host-root-equivalent on a laptop, and exempting local would mean the
  path every developer exercises is the one path never tested. A mismatch surfaces as
  `sandbox_runner_unauthorized`, deliberately distinct from "unavailable" and "rejected"
  so the operator message can say the service is up and only the credential is wrong.
- **Network isolation.** `backend`, `worker` and `sandbox-runner` share a dedicated
  compose network and the runner joins *no other*, so a container outside it cannot
  resolve or reach the runner at all. Authentication answers "who is calling"; the
  network answers "who can call".

`/health` is deliberately unauthenticated: it returns a constant, grants no capability,
and discloses nothing a 401 from any other route would not — while gating it would make
container liveness depend on auth configuration, so a mistyped token would read as "the
runner is down" rather than "the runner is misconfigured". It is the *only* open route:
the runner serves no OpenAPI schema or docs (`openapi_url`, `docs_url` and `redoc_url`
are all disabled, #561), because the schema route sits on the app outside the
token-gated router and would hand the exact request format of the socket holder's
endpoints to any unauthenticated caller.

**Residual risk.** The secret is a bearer credential in an environment variable, shared
by three services. It is not rotated automatically, and any process that can read the
API or worker environment can read it. That is a deliberate trade for the MVP: mTLS
between the three would remove the shared bearer but adds certificate lifecycle to a
compose stack an operator runs locally. Revisit if the runner is ever exposed beyond a
single deployment's private network.

### 3. Governed package installation

`run_python` gains an optional `packages` list. Package requirements are canonicalised
and their directly requested distribution names are checked against the effective
tenant `allowed_packages`/`denied_packages` policy; `*` is the explicit allow-all grant
and deny entries always win for a direct request. Dependencies resolved from an admitted
top-level requirement are part of that grant. A rejected package denies the run before
a container command executes.

The deny list is sent to the runner on every execution. The runner checks every
distribution in the resolved dependency tree before staging wheels for installation
(#509). Both tiers match distribution names using PEP 503 normalisation.

The admin write accepts bare distribution names ([#938](https://github.com/k-sandhu/lumen-copilot/issues/938)).
Version specifiers, extras, environment markers, and direct URLs produce a 422 with
instructions to enter a name. The existing limits of 300 characters per entry and
200 entries still apply (#565). Blank entries also produce a 422.

A stored legacy requirement such as `urllib3<2` denies the named distribution at
every version. The backend applies this rule to direct requests, including requests
for pre-installed distributions, and forwards the name to the runner. The runner
also applies the rule if a legacy client sends a requirement. Blank legacy entries
and canonical duplicates can be dropped. Losing an entry to the transport limits
blocks package installation, and a legacy entry with no parseable distribution
blocks explicit package requests until an admin corrects the policy. Runs with no
package requests still work.

For admitted requirements, the runner downloads binary distributions into its own
temporary directory, copies them into the session, and runs `pip install --no-index`
inside the offline container as root. Inputs are staged **after** installation. Thus a
package installer never receives tenant data and model-authored code never receives a
network route. Installed packages persist for the session generation.

**Amendment ([#504](https://github.com/k-sandhu/lumen-copilot/issues/504), 2026-07-29)
— a distribution the execution image already ships is admitted WITHOUT an install.**
As written, this section made every `packages=[...]` request fail in practice: a
tenant's `allowed_packages` starts **empty** (deny-by-default, #233), so even
`packages=["pandas"]` was denied — for a distribution sitting in the image — and the
only path to yes was an admin grant plus a wheel download. The check is now ordered:
deny entries still win over everything; then a requirement the image **provably**
satisfies (its distribution is in the image manifest, the shipped version satisfies
the requested specifier, and the request carries no extras or environment marker) is
admitted and **removed from what the runner is asked to install** — nothing is
fetched, so it works on a deploy with no route to an index; then the ordinary
allow-list decides the rest. The manifest is `sandbox_exec/requirements.txt`, mirrored
into `Settings.sandbox_preinstalled_packages`, with a test that fails if the two
drift. Two consequences are stated rather than hidden: a pin the image **cannot**
satisfy is a real install and still needs the allow-list (admitting it as "available"
would silently run a different version); and denying a pre-installed package refuses
the *request* but cannot make it un-importable — that requires a custom image.
Unchanged: model-authored code never gets a network route, and the per-tenant
`egress_allowed` flag does not open one, so arbitrary installation remains gated on
the **runner's** outbound access, which a locked-down deploy is expected to withhold.

### 4. Execution and persistence

- The runtime container starts once and remains idle between executions.
- Each execution writes its code and output directory under a run-specific path in the
  session workspace. `LUMEN_OUTPUT_DIR` identifies files to collect as artifacts.
- The general `/workspace` filesystem persists so later turns can reuse files and
  installed packages. Reset/close destroys it completely.
- `code_runs` records `sandbox_session_id` and `sandbox_generation` alongside the code,
  image digest, stdout/stderr, exit, duration, artifacts, and trace.
  The run's opaque sandbox UUID is historical data rather than a foreign key, so it
  survives deletion of the chat-scoped lifecycle row for audit/reconstruction.
- There is no automatic runtime/CPU/memory/PID limit. `duration_ms` and best-effort
  usage remain observational. The compatibility statuses `timeout` and `killed` remain
  readable for historical rows and explicit cancellation/runtime failures.
- **Amendment (PR #507 review, 2026-07-29): output COLLECTION is bounded.** The one
  exception to the line above, and it is not a limit on the run — it protects the
  *runner*. Collecting `LUMEN_OUTPUT_DIR` streams a tar of a model-controlled directory
  into the runner's memory, and the runner is the single Docker-socket holder, so a run
  that writes one very large file could push it past its container memory limit and let
  the OOM killer take code execution away from **every** tenant. `output_bytes_cap`
  existed on the wire but was typed `None` and read by nothing; it now carries
  `SANDBOX_OUTPUT_BYTES_CAP` (default 32 MiB), the runner clamps it to its own 64 MiB
  ceiling and applies that ceiling when the field is absent, and collection stops at
  the budget. Complete files up to the cap are returned; a file the budget cuts in half
  is **dropped rather than delivered short** (a truncated PNG or xlsx persisted as an
  artifact would be a silently corrupt deliverable), and the run's `stderr` says
  collection was partial. The execution itself is untouched — it still ran, and its
  status is unchanged.

### 5. Runner boundary and cancellation

The in-repo `sandbox_runner/` service is the only Docker-socket holder. Its internal API
supports ensure/inspect, execute, reset/close, and cancel. The application continues to
depend only on domain `SandboxRunner` types in `backend/app/sandbox/`.

Cancel destroys the run's matching container generation because arbitrary root processes
cannot be safely selectively terminated. If that generation is still current, the
application increments it so the next execution starts clean. A late cancellation of an
older run never destroys or advances a newer replacement. This is an explicit
user/operator action, not a timeout.

### 6. Audit and negative tests

Additive audit events record `sandbox_session.created`, `.reset`, `.closed`, and
`code_run.cancelled`. Required negative tests prove:

1. another chat/user/tenant cannot observe or reset a session;
2. the runtime has UID 0 but no host mounts, socket, app secrets, or network;
3. denied packages never reach the runner and admitted installs happen before inputs;
4. reset removes files/packages and advances the generation;
5. concurrent executions in one session serialize;
6. chat deletion closes the runner session;
7. non-local sandbox enablement with `runc` fails configuration validation.

## Consequences

- Multi-turn analysis becomes materially more capable: installed dependencies, cached
  datasets, generated intermediate files, and local indexes survive between tool calls.
- There is no automatic protection against infinite loops, fork bombs, disk growth, or
  resource monopolisation in this first version. Explicit cancel/reset is the recovery
  path. This is a deliberate sponsor decision and the largest residual operational risk.
- Root increases the consequence of a container-runtime escape. Mandatory gVisor outside
  local development and the no-mount/no-socket/no-network boundary are release gates.
- Long-lived mutable environments are less reproducible than immutable per-run images.
  Recording the session generation, installed requirements, code, and image digest is
  therefore mandatory.
- Package supply-chain risk remains even without sandbox egress. Admin package policy,
  binary-only downloads, pinned requirements where practical, and the audit trail are
  the initial controls; hash-locked organisation mirrors are a future hardening option.

**Amendment (PR #507 review, 2026-07-30) — the unbounded posture stays the default, but
it is now configurable, and two of the controls above are weaker than they read.**

- *Bounds.* "No automatic protection against … resource monopolisation" remains the
  shipped default and the sponsor decision stands. What was not decided is that the
  runner's wire schema typed `cpus`/`memory_bytes`/`pids_limit` as `None`, so a deploy
  that *wanted* a bound could not ask for one. Those fields now accept a positive value
  which the engine applies as `--cpus`/`--memory`/`--pids-limit`, and
  `SANDBOX_SESSION_LIMITS_ENABLED` (default **off**) is how a deploy opts in. Absent, the
  container is created exactly as before. They bound a long-lived session rather than one
  run, so a bound that suits one turn can still stop a later turn in the same chat. There
  is still **no wall clock**: nothing enforces one, so the field stays unsettable.
- *Supply chain.* "Binary-only downloads … and the audit trail" understates the exposure.
  §3's install path fetches from the **default public PyPI with no hash pinning and no
  index pin** — ADR-0013 §3's "admin-allowlisted, hash-pinned internal mirror" is not
  implemented (see the matching amendment there). And the audit row records only the
  **top-level** requested name, while the wheelhouse is resolved with dependencies, so a
  *denied* distribution can still be installed as a transitive dependency of an allowed
  one and nothing in the trail names it.
