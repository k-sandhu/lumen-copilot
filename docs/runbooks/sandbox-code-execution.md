# Runbook — enabling `run_python` code execution (#503, #504)

> **What this covers.** Turning the code-execution sandbox on for a deploy, and
> what the sandbox can and cannot do once it is on: which image model-authored
> Python runs in, which packages are usable, and why arbitrary `pip install` is
> not (ADR [0013](../architecture/0013-code-execution-sandbox.md),
> ADR [0020](../architecture/0020-reusable-root-sandbox-sessions.md)).
>
> **Why it's a runbook.** Two of the four things that must be true are *outside*
> the application: an image on the host Docker daemon and a running
> `sandbox-runner` service. Neither is something the app can fix for you, and
> until #503 the documented default named an image that could not do data work at
> all.

---

## 0. The four independent gates

A blocked run is always one of these. They are checked in this order, and each one
records a distinct **`reason_code`** (issue #502):

| # | Gate | Where | `reason_code` |
|---|---|---|---|
| 1 | `SANDBOX_ENABLED` — the deploy kill-switch | `.env`, needs an API + worker restart | `sandbox_disabled_deploy` |
| 2 | Tenant sandbox policy `enabled` | Admin → Code execution | `sandbox_policy_absent` / `sandbox_disabled_tenant` |
| 3 | Tool policy for `run_python` | Admin → Tools; the assistant's allow-list (builder → *Tools*) | `tool_policy_absent` / `tool_policy_disabled` / `approval_required_unavailable` (the tool is simply never offered when the allow-list omits it) |
| 4 | `sandbox-runner` reachable | compose `sandbox` profile | `sandbox_runner_unavailable` (nothing answered) / `sandbox_runner_rejected` (it answered 4xx) / `sandbox_runner_error` (it answered 5xx) |

Gate 4's three codes are three different jobs, so do not read any of them as "the
runner is down":

- `sandbox_runner_unavailable` — nothing answered. Start the service (§4).
- `sandbox_runner_rejected` — it answered and refused: a package it could not
  download, an invalid requirement, a session generation it no longer holds. The
  service is fine; `docker logs lumen-copilot-sandbox-runner-1` has the rejected
  request (`sandbox.runner_refused` on the backend side carries the status code).
- `sandbox_runner_error` — it answered 5xx. Usually **a missing execution image**:
  the runner cannot launch what is not on the host daemon, and never pulls it.
  Build it first (§1).

> **Read the `reason_code`, not the run's `stderr`.** A refusal is written twice, on
> purpose. The run's `stderr` is the tool reply the *model* reads and the user sees
> in the transcript, so it is deliberately control-neutral — "Code execution is
> turned off for this deployment. Ask an operator to enable it." It names no
> environment variable, no internal service, and no restart step, because a
> retrieved document can instruct the assistant to quote a tool error verbatim.
> The operator sentence — the one that names `SANDBOX_ENABLED` or `sandbox-runner` —
> goes to the structured log (`sandbox.run_denied` / `sandbox.session_start_failed`
> / `sandbox.run_failed`, field `reason_code`) and to `audit_events.metadata`
> (`reason_code` + `reason`). §5 shows the query.

## 1. Build the execution image (do this BEFORE enabling)

`sandbox_exec/` builds `lumen-sandbox-exec` — the image model code runs **in**. It
is deliberately *not* `lumen-sandbox-runner`, which is the small control plane that
holds the Docker socket. (Before #503, `SANDBOX_IMAGE` defaulted to the control-plane
image, so every run had fastapi and pydantic available and **no pandas, numpy, or
matplotlib** — the capability could not do the data work it exists for.)

The runner drives the **host** Docker daemon through the mounted socket, so the
image must exist **there** before code execution is enabled.

> **Correction (was wrong until this PR).** This runbook used to say "nothing pulls
> it from a registry". That was false: docker-py's `containers.run` catches
> `ImageNotFound` and **pulls**, so a typo'd or tampered `SANDBOX_IMAGE` became a
> registry fetch performed by the one process holding the Docker socket — and the
> fetched image then executed as contained root. The runner now resolves the image on
> the local daemon *first* and refuses with **503 "sandbox execution image is not
> present on the host daemon"** when it is missing. Getting the image onto the host is
> an operator step (`build`, or an explicit `docker pull` of the digest); the runner
> will not do it for you.

```bash
# From the repo root — the documented build command:
docker compose --profile sandbox build sandbox-exec-image

# Equivalent without compose:
docker build -t lumen-sandbox-exec:0.1.1 ./sandbox_exec

# Confirm the host daemon has it (this is the daemon the runner drives):
docker image inspect lumen-sandbox-exec:0.1.1 --format '{{.Id}}'
```

### Pin the reference the runner launches (not just the base layer)

`sandbox_exec/Dockerfile` pins its **base** by digest, but that is a build-time fact
about a layer. What tenant code actually executes in is whatever `SANDBOX_IMAGE`
resolves to **at launch**, so that value is validated at boot:

| `SANDBOX_IMAGE` | `ENVIRONMENT=local` | anything else, `SANDBOX_ENABLED=true` |
|---|---|---|
| `lumen-sandbox-exec:0.1.1` | accepted (trust-on-first-build) | **refused** — needs a digest |
| `lumen-sandbox-exec@sha256:<64 hex>` | accepted | accepted |
| `lumen-sandbox-exec:0.1.1@sha256:<64 hex>` | accepted | accepted |
| `lumen-sandbox-exec:latest` | **refused** | **refused** |
| `lumen-sandbox-exec` (bare name) | **refused** | **refused** |

A tag is mutable on the daemon: anyone who can retag it picks what model-authored
code runs in, with no deploy and no audit trail. In local dev the tag is accepted
because you built the image yourself, on this daemon, from this checkout — outside
local dev that assumption does not hold, so the digest is mandatory.

Outside local dev this means the image comes from a registry you pushed it to (a
purely local build has no `RepoDigests` entry until then), and — because the runner
never pulls (§1 above) — you `docker pull` that digest onto the **host** daemon
yourself before enabling code execution:

```bash
# Get the digest of the pushed image, then pin and pre-pull it on the sandbox host:
docker image inspect <registry>/lumen-sandbox-exec:0.1.1 --format '{{index .RepoDigests 0}}'
docker pull <registry>/lumen-sandbox-exec@sha256:<64 hex>   # on the host the runner drives
```

Smoke-test the image the way the runner launches it — uid 0, all capabilities
dropped, no network — and confirm headless matplotlib really works:

```bash
docker run --rm --network none --cap-drop ALL \
  --security-opt no-new-privileges:true --user 0:0 \
  lumen-sandbox-exec:0.1.1 python -c \
  "import matplotlib; matplotlib.use('Agg'); import pandas as pd, numpy as np, matplotlib.pyplot as plt; \
   df = pd.DataFrame({'x': np.arange(10), 'y': np.arange(10) ** 2}); \
   df.plot(x='x', y='y').figure.savefig('/workspace/chart.png'); print('ok', df.y.sum())"
```

**Two traps this build already handles** — both were real failures, not theory:

- **`/workspace` is 0777, not owned by a user.** `--cap-drop ALL` takes
  `CAP_DAC_OVERRIDE` away from uid 0 as well, so root obeys ordinary permission
  bits. With a `sandbox`-owned `/workspace`, the runner's first `mkdir -p` failed
  with EACCES *as root* and every run died as "sandbox preparation command failed".
- **`MPLCONFIGDIR=/opt/mplconfig`, world-writable, font cache warmed at build
  time.** Unset, matplotlib writes to `$HOME`; non-writable, it falls back to a
  temp directory and prints a warning that lands in the run's captured stderr.
  Under the ADR-0020 layout (writable rootfs) the pre-warmed cache is used as-is.
  Under a stricter read-only-rootfs layout it still works — matplotlib rebuilds the
  cache in `/tmp`, slower and with that warning.

## 2. Enable the deploy switch and start the runner

```bash
# .env
SANDBOX_ENABLED=true
# SANDBOX_IMAGE=lumen-sandbox-exec:0.1.1   # the default; must be tag- or digest-pinned
#                                          # (digest REQUIRED outside ENVIRONMENT=local)
# SANDBOX_RUNTIME=runsc                    # REQUIRED outside ENVIRONMENT=local (gVisor)

docker compose --profile sandbox up -d sandbox-runner
docker compose restart backend worker        # SANDBOX_ENABLED is read at startup
```

`sandbox-exec-image` is a build-and-verify service, not a daemon: it prints the
stack it ships and exits 0. An `Exited (0)` container is the expected steady state.

Outside `ENVIRONMENT=local`, `SANDBOX_ENABLED=true` with `SANDBOX_RUNTIME=runc`
**fails configuration validation at boot** (ADR-0020 §2) — root-capable sandboxes
require gVisor there.

`SANDBOX_RUNTIME` is read **twice, from the same `.env`**: the backend validates it
(gVisor mandatory outside local), and compose passes it to the `sandbox-runner`
service, which is what actually launches containers with it. That is deliberate — the
runner takes the runtime from **its own** configuration, never from a request, so a
caller cannot pick `runc` for one session on a gVisor deploy.

**Restart `sandbox-runner` after changing it**
(`docker compose --profile sandbox up -d sandbox-runner`). If you restart only the
backend and worker, the two sides disagree and the runner **refuses every session**
with `409 sandbox runtime mismatch: this runner is configured for '<x>' but the
session asked for '<y>'` — deliberately loud, because the alternative is a deploy that
believes it is on gVisor while every container runs under plain `runc`. A value that
is neither `runc` nor `runsc` makes the runner refuse to serve at all.

## 3. Enable it for a workspace and an assistant

1. **Admin → Code execution**: turn the tenant sandbox policy **on**.
2. **Admin → Tools**: enable `run_python` for the tenant. Leave *requires approval*
   **off** unless an interactive approval path exists (#501) — a tool marked as
   requiring approval is refused, not queued for a human.
3. Add `run_python` to the **assistant's allow-list**: open the assistant in the
   builder (Assistants → the assistant → *Tools*), tick **Run Python (code
   execution)**, Save, and Publish. It is `default_offered=False`, so no ad-hoc chat
   offers it — an assistant grant is the only way a model is offered the tool.

   The picker reads `GET /tools` (issue #505), so it shows every registered tool with
   its risk tier and *this tenant's* effective policy. `run_python` is flagged **T2 /
   side-effecting**; if step 2 was skipped the row reads *"Requires approval"*, and if
   an admin disabled the tool for the tenant the row reads **Unavailable** and cannot
   be ticked. Before #505 the picker was a hardcoded list of four retrieval tools, so
   this grant could only be made with a direct database write.

Changing the image later does **not** re-image live chat sandboxes: a sandbox keeps
the `image_digest` it was created with until it is **reset** (`POST
/chat/sessions/{id}/sandbox/reset`) or closed. After switching `SANDBOX_IMAGE`,
reset any chat that already has a sandbox.

## Hardened deployment profile

[ADR-0036](../architecture/0036-hardened-sandbox-profile.md) defines the optional
hardened profile. The default is `SANDBOX_PROFILE=compatibility`, including
the existing local Compose runner. Both modes remain subject to the deployment
switch and tenant and tool policy.

Use a dedicated Linux Docker Engine with the `runsc` runtime and CPU, memory,
swap and process controls available. Preload the reviewed `sandbox_exec` image
by digest. Enroll the daemon ID and server TLS identity, and configure its
`lumen.sandbox.execution.host=true` daemon label. The runner validates those
controls before it can use the daemon. Keep the daemon isolated from other
applications and use a firewall that limits its API to the runner.

The hardened runner accepts `SANDBOX_DOCKER_HOST=tcp://<host>:<port>`,
`SANDBOX_EXECUTION_DAEMON_ID`, and the paths to its dedicated client CA,
certificate and key in `SANDBOX_DOCKER_CA`, `SANDBOX_DOCKER_CERT` and
`SANDBOX_DOCKER_KEY`. The TLS client verifies the daemon certificate and
hostname. Use Docker Engine API 1.43 or newer. Keep the client key readable
only by the runner identity and its operators. Keep the runner token on the
API, worker and runner. No execution container receives either credential.

[The standalone Compose template](../../deploy/sandbox/compose.hardened.yaml)
uses existing private caller and engine networks and mounts only the three
TLS files. Its non-root runner UID 10001 must be able to read those files.
Use a reviewed, digest-pinned runner image and keep a single runner replica.
Stop the old runner before starting its replacement. The replacement removes
the earlier runner's marked hardened containers and anonymous workspaces
before serving requests. Never point two active runners at the same daemon.

Set `SANDBOX_PROFILE=hardened`, `SANDBOX_RUNTIME=runsc`, the pinned
`SANDBOX_IMAGE`, and matching nonempty runner token in the API and worker.
Set `SANDBOX_RUNNER_URL` to the private hardened runner address. Keep
`SANDBOX_SESSION_LIMITS_ENABLED=true`. The authenticated `GET /ready`
must return `{"status":"ready","profile":"hardened"}`. The public `/health`
endpoint reports liveness only. Readiness failures and profile mismatches
refuse new execution. Resolve the reported control before enabling the sandbox.

Hardened workloads run as uid/gid 1000 with their working directory at
`/workspace/work`. Write artifacts to `LUMEN_OUTPUT_DIR`. Staged inputs and
code are read-only copies, and each run accepts at most 64 input files and
16 MiB of staged data or the configured scratch cap, whichever is smaller.
The profile accepts only packages already in the pinned image. Rebuild and
review the image to change the package set. Root filesystem writes, network
access, and runtime installs remain unavailable.

The hosted daemon and its network isolation must be verified at deployment.
The repository's offline checks use synthetic requests and an in-memory
daemon. They do not establish gVisor performance or physical host separation.
If both the runner and producer die, a replacement can remove orphaned
workspaces. Live admission expires through the existing lease TTL. The
profile does not reconcile abandoned application history rows.

## 4. What packages a run can use

**Pre-installed — always available, no install, no network.** The execution image
ships the ADR-0013 §3 stack, pinned in `sandbox_exec/requirements.txt`:

`numpy`, `pandas`, `matplotlib` (headless `Agg`), `openpyxl`, plus their pinned
transitive dependencies (`pillow`, `fonttools`, `contourpy`, `cycler`, `kiwisolver`,
`pyparsing`, `python-dateutil`, `six`, `packaging`, `et_xmlfile`).

`import pandas` just works, and so does an explicit
`run_python(packages=["pandas"])` — even though a new tenant's `allowed_packages`
list is **empty**. That list governs *installs*, and something already in the image
needs none (issue #504). `Settings.sandbox_preinstalled_packages` mirrors the
manifest, and `backend/tests/test_sandbox_exec_image.py` fails if the two drift.

Read that guard for exactly what it is, because this runbook previously overstated it:
it compares **config to `requirements.txt`** — two files in the repository — and never
looks at the image. `SANDBOX_IMAGE` is a mutable tag, so a stale or retagged build
passes it while admission skips the install for a distribution that is not in the
container, and the run then fails on `ModuleNotFoundError`. The check that catches that
needs a real container and lives in the live suite (§6). Outside local dev the digest
pin is what stops the tag drifting in the first place.

To override the manifest for a custom image, use the comma form — the field takes a
comma-separated list of `name==version` pins, e.g.
`SANDBOX_PREINSTALLED_PACKAGES=numpy==2.5.1,pandas==3.0.5`. An **empty** value means
"this image ships nothing" and refuses every `packages=[...]` request, so leave the
variable unset unless you really are running a custom image. (Until this PR the
documented comma form could not be set from the environment at all: any value —
including the empty one shipped commented in `.env.example` — raised `SettingsError`
and took the API *and* the worker down at boot.)

**Anything else is a real install, and it needs two things:**

1. the distribution on the tenant's `allowed_packages` list (Admin → Code
   execution) — deny entries always win **for a direct request** (ADR-0020 §3);
2. **outbound network from the `sandbox-runner` service**, which downloads binary
   wheels into its own temp directory and copies them into the offline container
   (ADR-0020 §3).

> **`allowed_packages = ["*"]` is allow-all.** ADR-0020 §3 defines `*` as the explicit
> allow-all grant, so with it the *model* picks any public distribution name it likes
> and the runner fetches it. That is a deliberate escape hatch, not a default — a new
> tenant's list is empty. Grant named distributions unless you mean "anything on PyPI".

**Denied packages take distribution names** such as `urllib3`. The admin API
returns 422 for versions, extras, markers, and URLs. An existing entry such as
`urllib3<2` denies all versions of `urllib3`. Replace that entry with `urllib3` when
updating the policy. Denials apply both to direct package requests and to every
dependency the runner resolves, before the runner stages wheels in the container.

**The limitation, stated plainly.** Model-authored code **never** gets a network
route — the execution container is created with `--network none`, always. The
per-tenant `egress_allowed` / `egress_allowlist` settings do **not** open one for it
under ADR-0020, and enabling them will not make `pip install` work from inside a
run. On a deploy where the runner itself cannot reach a package index (the intended
locked-down posture), **the pre-installed stack is the whole story**: a request for
anything else is refused with a message saying so. Widen the capability by curating
the image (`sandbox_exec/requirements.txt` + a version bump), not by opening egress.

One honest wrinkle: denying a pre-installed package (e.g. `matplotlib`) refuses a
`packages=["matplotlib"]` *request*, but the distribution is still importable
because it is baked into the image. To make it genuinely unavailable, build and
pin a custom execution image without it.

### Immutable analytical Python runtime profiles & hash-locked installs (#1067, ADR-0038 §5)

Two curated, hash-verified Python runtime profiles ship with canonical SHA-256 manifests and CycloneDX 1.5 SBOM metadata (kept byte-identical across `sandbox_exec/profiles/`, `sandbox_runner/lumen_sandbox_runner/profile_manifests/`, and `backend/app/sandbox/profile_manifests/`):

| Profile ID | Aliases | Image | Stack | Runtime Installs | DuckDB External Access |
|---|---|---|---|---|---|
| `base` | `python-base` | `lumen-sandbox-exec:0.1.1` | `numpy`, `pandas`, `matplotlib`, `openpyxl` + closure | Hash-locked only (`SANDBOX_PACKAGE_LOCKFILE`) | Disabled (`LUMEN_DUCKDB_DISABLE_EXTERNAL_ACCESS=1`) |
| `python-data-science` | `analytics` | `lumen-sandbox-exec-analytics:0.1.0` | `numpy`, `pandas`, `scipy`, `pyarrow`, `duckdb`, `polars`, `matplotlib`, `openpyxl` + closure | **Forbidden (fail-closed)** | Disabled (`LUMEN_DUCKDB_DISABLE_EXTERNAL_ACCESS=1`) |

Build the immutable analytical execution image with hash verification at build time (`--require-hashes --only-binary=:all: --no-deps`):

```bash
docker compose --profile sandbox build sandbox-exec-analytics-image
```

Select the runtime profile via `SANDBOX_RUNTIME_PROFILE=python-data-science` (or alias `analytics`) on the API, worker, and `sandbox-runner` alongside the digest-pinned `SANDBOX_IMAGE`. Every `code_runs` row records `runtime_profile`, `image_digest`, and `resolved_packages`; admins inspect verified profiles and SBOM metadata via `GET /api/v1/admin/sandbox-profiles`.

**Hash-locked interactive installs (closes ADR-0013 line 71):**
- Interactive runtime package installs (`base` + `compatibility` profile) **fail closed** unless `SANDBOX_PACKAGE_LOCKFILE` points to an admin-curated, hash-pinned lockfile (JSON closure or pip `--hash=sha256:...` requirements).
- Unhashed entries, unpinned specifiers, missing lock entries, unknown distributions, incompatible ABI/platform wheels, sdists, tampered wheel hashes, and denied transitive dependencies (including legacy versioned deny entries from #938) are all refused **before** any wheel is staged into a container.
- Prefer pre-staging verified wheels via `SANDBOX_WHEELHOUSE_DIR` so the Docker-socket holder performs zero network downloads; if mirror downloads are enabled, `SANDBOX_PACKAGE_INDEX_URL` is mandatory (public PyPI is disabled fail-closed) and downloads run with `pip download --require-hashes --only-binary=:all: --no-deps -r <generated-lock>`.
- Container installation always runs offline with `python3 -I -m pip --isolated install --require-hashes --only-binary=:all: --no-deps --no-index --find-links ... -r <generated-lock>` and zero model-provided CLI package arguments.

Two things #509 *did* close without any configuration:

* **A denied distribution can no longer arrive as a transitive dependency.** The deny
  list is re-applied to the resolved wheelhouse on the runner, before anything is
  staged into the container, and a match refuses the run.
* **`code_runs.resolved_packages` records what actually installed** — name, version
  and sha256 per wheel — so you can answer "did any run install X?" from the trail
  instead of guessing from the top-level request.

### Effective limits (ADR-0029, Proposed; owner review required)

Sessions now receive deployment CPU (1 core), memory (512 MiB), process (128),
wall-clock (30s) and scratch (256 MiB) ceilings by default. Tenant admins may
narrow runtime, memory, concurrency (default 2) and daily runtime (default 3600s)
under **Admin → Sandbox governance**. Above-ceiling writes return 422. That panel
shows the effective source and the actual Redis lease/counter usage, including
active runtime reservations; unavailable accounting shows unknown usage and
refuses new executions. Daily budgets reset at UTC midnight. A run spanning the
boundary settles against the date on which it reserved its budget.

```bash
# Deployment ceilings; restart the backend/worker to load changed config.
SANDBOX_SESSION_LIMITS_ENABLED=true
SANDBOX_CPUS=1.0
SANDBOX_MEMORY_BYTES=536870912
SANDBOX_PIDS_LIMIT=128
SANDBOX_WALL_CLOCK_SECONDS=30
SANDBOX_SCRATCH_BYTES=268435456
SANDBOX_MAX_CONCURRENT_PER_TENANT=2
SANDBOX_DAILY_RUNTIME_SECONDS_PER_TENANT=3600
```

The next ensure recreates a container if its live bounds differ. Scratch is a
sized tmpfs, mounted as an anonymous volume (`docker volume ls` shows it while
the session container exists; removing the container removes it). It is never a
plain `--tmpfs` mount, which Docker's copy API cannot reach (#838). The base
filesystem is read-only, and home/temp/packages live in
`/workspace`. Tmpfs consumes the session's memory allowance and swap is disabled.
Overages destroy the environment and persist `code_runs.effective_limits` plus
`termination_reason` (`sandbox_limit_wall_clock|memory|pids|scratch|output`).
A following run gets a fresh environment. Output collection retains its existing
32 MiB / 64-file ceiling and each stream retains at most 256K characters; an
output overage now reports a failed run with only complete files retained.

`SANDBOX_SESSION_LIMITS_ENABLED=false` is an explicit emergency compatibility
opt-out for **container** bounds; deadlines, output caps and tenant accounting
remain enforced. Use only while resolving a migration problem, then restore it.
Governed packages remain importable from `/workspace/.packages` under either
posture. A changed version replaces the prior distribution's files and metadata;
the run's wheel resolution describes the version imported by that execution.
Session files persist after normal executions, while detached background processes
are killed before output collection and accounting settlement. Cleanup failure
destroys the environment. Acquisition, preparation, descendant cleanup and output
collection share the execution deadline; expiry also kills and reaps runner-side
package acquisition instead of leaving it occupying a worker thread.
A live producer renews its fenced concurrency lease during execution and pending
cancellation, including retry waits (exponential backoff, 1s doubling to 60s). Failed/interrupted kills remain pending on
the same execution: `code_run.cancelled` has outcome `error` and a safe reason
code. Only confirmed termination records `killed` and an allowed cancellation,
then settles/releases admission once. Only the first failed attempt adds that error audit — one error row per execution, latched on the single ownership object that holds lease, heartbeat and reservation and is handed onward whenever a Stop, deadline or shutdown interrupts unconfirmed cleanup; later attempts are logged (`sandbox.kill_unconfirmed`). Renewal failure requests cleanup of the in-flight remote call only — a run whose execution already returned finalises normally, and an accounting-loss kill records `sandbox_accounting_unavailable`, not a user `cancelled` — and it never
confirms termination or refunds admission. The first established cause wins the run's `termination_reason`: an accounting loss latched before a Stop stays `sandbox_accounting_unavailable` (never an allowed `code_run.cancelled`) while the chat turn still shows the Stop; a Stop seen first stays `cancelled`, including a Stop already pending when the producer first observes the accounting loss (ties go to the Stop). A producer genuinely dying during pending
cleanup stops renewal and leaves the daily reservation charged. A failure to record a failed kill (its audit or commit) is one more unconfirmed attempt, retried with the same backoff; it never releases admission.
A killed worker's concurrency lease expires after the run budget plus cleanup
grace; its un-settled daily reservation remains conservatively charged. Redis
outages fail closed (`sandbox_accounting_unavailable`) and never fall back to a
process-local count. Look for typed denial reasons in `code_run.denied` audit
metadata and the persisted code run.

**And the `sandbox-runner` service itself has full outbound internet.** Compose gives
it the default bridge network (it needs one to reach PyPI at all), and it is the process
holding the Docker socket. Nothing in this repository restricts where it can connect.
The "intended locked-down posture" described above is a posture the **operator** creates
— an egress policy on that service, or a network with no route out — not something the
default compose file gives you. Model-authored code is unaffected either way: its
container is always `--network none`.

## 5. Verify a real run

Ask an assistant whose allow-list includes `run_python` something that forces
execution, e.g. *"Using Python, compute 5! and print it."* Then check the record:

```bash
docker exec lumen-copilot-postgres-1 psql -U lumen -d lumen -tAc \
  "select status, exit_code, left(stdout, 40), left(stderr, 120), image_digest
     from code_runs order by created_at desc limit 3;"
```

- `status=succeeded` with your output in `stdout` → all four gates are open.
- `status=denied` or `status=failed` → the run's `stderr` is the model-facing line
  and is deliberately non-specific (§0). The gate that refused is in the audit row:

```bash
docker exec lumen-copilot-postgres-1 psql -U lumen -d lumen -tAc \
  "select action, metadata->>'reason_code', metadata->>'reason'
     from audit_events where resource_type = 'code_run'
     order by created_at desc limit 5;"
```

- `reason_code=sandbox_runner_unavailable` → nothing answered: the runner is down.
- `reason_code=sandbox_runner_error` → it answered 5xx; most often the execution
  image is missing from the host daemon (§1). The runner answers
  `503 sandbox execution image is not present on the host daemon` for that case,
  and never pulls the image to fix it for you.
- `status=failed` / `sandbox_limit_output` with a missing file, with *"Only part of the
  output directory was collected"* in `stderr` → the run wrote more than
  `SANDBOX_OUTPUT_BYTES_CAP` (default 32 MiB). Collection is budgeted because the
  runner spools those bytes on disk and is the single Docker-socket holder. Files
  that exceed the remaining budget are withheld.
  Collection follows archive order, so one oversized file also costs you the files
  after it — verified live: with the cap set to 4 KiB, a run writing `big.bin` (2 MB)
  and `small.txt` returned **no** files and that stderr note. The bounded runner
  reports `failed` / `sandbox_limit_output`. Write fewer/smaller files, or raise the cap (the runner
  clamps it to 64 MiB).


### Private binary transfer rollout

Upgrade the worker and runner together so the worker uses the authenticated,
versioned binary endpoint. Keep the runner on the internal network and use the
same runner token on both sides. A stale runner refuses the new endpoint. The
worker has no automatic protocol fallback. The runner retains the earlier JSON
endpoint for explicit compatibility, with a 2 MiB decoded file budget.

The binary transfer uses temporary disk for staged inputs and verified outputs.
Keep scratch disk available on the worker and runner hosts. Each request can
stage up to 32 MiB, and each runner process admits at most two binary transfers
at once. The worker limits in-flight transfers and retained output spools to four
per process. Output is limited by the smaller of the configured budget and 64 MiB.
The artifact store applies its own file limit. Governed analytical inputs
require the enrolled hardened profile and the separately enrolled application
resolver. Analytical creation intent is tracked within the runner process. If
the service restarts during an unconfirmed create, confirm that the dedicated
daemon has finished processing the old request and that the generation's
resources are gone before relying on an earlier Stop. See [spec 0053](../specs/0053-bounded-sandbox-transfer.md).

## 6. Verify it automatically — the live execution test (#506)

Everything in §5 is a human looking at a database row. The automated equivalent is
`backend/tests/test_sandbox_execution_live.py`, which runs **real Python in a real
container** through the real `HttpSandboxRunner` seam and asserts the real stdout.

> **Why it exists.** Every other sandbox test substitutes something for reality — a
> mock HTTP transport, a fake `SandboxRunner`, a fake Docker client, or the
> Dockerfile read as *text*. None of them ever executed a line of Python, which is
> exactly how the defects behind #501–#505 all shipped under a green suite.

It needs the `sandbox` compose profile up (§2) **and** the execution image built
(§1), with matching `SANDBOX_RUNNER_TOKEN` in backend and runner. The fixture uses
that configured token exactly as production does. `/health` is public liveness;
authenticated exact-UUID inspection and ensure establish actual capability readiness.
Run twice, serially, from the repo root:

```bash
docker compose exec backend sh -lc \
  "UV_PROJECT_ENVIRONMENT=/tmp/lumen-dev-venv RUN_LIVE=1 \
   uv run --frozen --extra dev pytest -n 0 -q -s -m live -p no:cacheprovider tests/test_sandbox_execution_live.py"
# Repeat the same command a second time; each invocation must pass independently.
```

It runs from **inside the backend container** because ADR-0020 §2 gives the runner
no published host port — the compose network is the only way in, which is also
exactly how the worker reaches it. Two details are not optional:
`UV_PROJECT_ENVIRONMENT` keeps the dev venv out of the bind-mounted `/app`, where it
would otherwise land on the host checkout's own `backend/.venv`, and
`-p no:cacheprovider` keeps `.pytest_cache` out of that same mount. (Wrapping it in
`sh -lc "…"` also stops Git Bash on Windows from rewriting `/tmp/...` into a Windows
path.) To run it from the host instead, point `SANDBOX_RUNNER_URL` at a forwarded
port.

What it covers, all against the live runner:

| Case | Asserts |
|---|---|
| stdlib | exact stdout, `exit_code=0`, empty stderr, a measured duration |
| pandas + numpy | the ADR-0013 §3 stack computes (#503) |
| image manifest | the distributions **installed in the container** match `SANDBOX_PREINSTALLED_PACKAGES` at exactly the configured versions. The offline drift guard compares two files in this repository and never looks at the image; `SANDBOX_IMAGE` is a mutable tag, so a stale or retagged build passes it while admission skips installs for packages that are not there — and the run then dies on `ModuleNotFoundError`. This is the only check that catches it. |
| control-plane absence | `fastapi` / the Docker SDK are **not** importable — proof the run is in `lumen-sandbox-exec`, not `lumen-sandbox-runner` (#503) |
| matplotlib | backend is `Agg`, no font-cache warning on stderr, and the rendered PNG comes back through output collection |
| **negative** — egress | a raw IP, a DNS name and the metadata IP all fail closed (`--network none`, ADR-0013 §5 G2–G4) |
| **negative** — crash | a raising script is reported `failed` with exit 1 and its traceback |
| session reuse | a second execution in one generation sees the first one's files (ADR-0020 §4) |
| mount/secret boundary | no engine socket, host mounts or application credentials inside the execution container |
| authentication negatives | missing, wrong and non-ASCII token return 401 before creation; independent of the positive session fixture |

**It is off by default and never passes silently.** The opt-in is a strict
`RUN_LIVE=1` (only that exact string), and reachability is probed inside a fixture,
so a default `uv run --extra dev pytest` opens no socket and starts no container. If
you opt in and the runner is not there, it **skips with the configuration key and
start command** — it never reports green. HTTP health errors fail instead of being
misreported as a transport outage. A reachable runner that rejects authentication
fails with token-matching guidance, never image-build advice. Authenticated 4xx,
transport faults, runner/image/daemon 5xx, and failed tenant Python have separate
outcomes. The runner currently maps missing-image lookup and daemon lookup failures
to the same response, so the harness honestly recommends checking both image and
daemon logs; it cannot distinguish those two from this API seam.

The fixture reserves a fresh UUID, verifies it is absent, ensures it, then verifies
its authenticated inspection. It deletes only a confirmed-created session and verifies
404 afterwards. Setup authentication failure never triggers DELETE. A failed ensure
with a lost response probes only its own UUID for possible partial creation. If that
probe is also unavailable, creation remains unconfirmed and the primary setup failure
is retained; the host residue audit must resolve that uncertainty. Cleanup failures
remain hard failures without echoing exception/cause text or credentials. If setup
already failed and cleanup fails too, the primary failure is retained with a safe
exact-UUID cleanup note rather than being replaced by the cleanup error.

With `-s`, safe `sandbox-live session=<uuid> generation=1 state=...` lines identify
all test-owned sessions. Before each invocation, snapshot host container IDs and
states (including any existing `com.lumen.sandbox.managed=true` containers). After it,
verify each exact `lumen-sandbox-<test-uuid>-1` is absent and every pre-existing ID/state
is unchanged. Inspect by exact UUID/name; never wildcard-delete `lumen-sandbox-*` or
reset another chat's container. Keep the runner's own logs and test output for a
credential-leak scan, without printing the configured token. Stop any isolated test
runner after both passes. Do not count opt-out skips as live evidence.

`backend/tests/test_sandbox_execution_gating.py` guards that gate offline (strict
opt-in parse, no import-time socket, every live test marked, and a named skip when
the runner is absent). It needs no Docker and runs in the normal suite.

What it does **not** cover, so read it honestly: the policy layers above the runner
(§0 gates 1–3), and the persistence of a `code_runs` row. Those have their own
offline tests; §5 remains the end-to-end check through chat.

## 7. Bump the execution image

1. Edit `sandbox_exec/requirements.txt` (keep every entry a `==` pin).
2. **Re-resolve the base digest.** A digest pin freezes the Debian userland too, so a
   stale pin is months of unpatched libc/openssl in the image that parses tenant
   spreadsheets as (contained) root. Do this on *every* bump, not only when the Python
   version changes:

   ```bash
   docker pull python:3.12-slim-bookworm
   docker image inspect python:3.12-slim-bookworm --format '{{index .RepoDigests 0}}'
   ```

   Put the resolved `name:tag@sha256:…` on the `FROM` line and record the date in the
   comment above it and in `requirements.txt`.
3. Bump the tag in `docker-compose.yml` (`sandbox-exec-image`) and the
   `SANDBOX_IMAGE` default in `backend/app/core/config.py`. Bump it for a base-digest
   change too: leaving one tag meaning two different images is exactly the mutable-tag
   hazard the boot validators exist to prevent.
4. Mirror the manifest into `_DEFAULT_SANDBOX_PREINSTALLED_PACKAGES` in the same
   file — the drift test fails until you do.
5. Rebuild (§1), then **reset** existing chat sandboxes so they pick it up. Re-run the
   live suite (§6): it asserts that the image on the host really ships the configured
   pins at the configured versions, which is the one check that catches a stale build.


## Inspect committed Python outputs

[Spec 0048](../specs/0048-sandbox-output-and-tool-accounting.md) distinguishes
Python execution from the file capture attempt. For a successful process with
partial or failed capture, inspect the code run and use only the artifact links
that were confirmed. A complete empty capture means the run produced no files.
An absent capture status on a historical run or an older runner means there is
no reliable completeness record.

Use the code-run ID to inspect execution. Use the artifact ID for the download.
The artifact's code-run, message, invocation and parent run provenance come from
the controlled execution context. The code run appears with the tool invocation
when a saved answer is reopened. The Context tools section counts persisted
invocations across the session, independent of visible message history.

Capture respects the artifact MIME and size rules and the runner's count and
byte ceilings. On a write failure, inspect the safe result status and
`code_run.finished` metadata. Successful siblings may remain available.
An unavailable read-back leaves reserved object bytes for reconciliation in
[#819](https://github.com/k-sandhu/lumen-copilot/issues/819).
