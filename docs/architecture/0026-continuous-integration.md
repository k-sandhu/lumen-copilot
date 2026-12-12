# 26. Continuous integration

- **Status:** Accepted (explicit sponsor instruction in #655)
- **Date:** 2026-10-02
- **Tracking:** [#655](https://github.com/k-sandhu/lumen-copilot/issues/655)
- **Closes:** OD-7

## Decision

GitHub Actions runs two independent jobs on every pull request and on pushes to
`main`. The backend installs locked uv development dependencies, checks Ruff
lint and formatting, runs strict `mypy app`, and executes the full offline pytest
suite with two xdist workers and `loadfile`. The frontend installs frozen pnpm
dependencies, then runs lint, typecheck, Vitest, and build. These are the same
commands developers run locally.

Use only official GitHub actions pinned to major versions. Install pinned uv and
pnpm releases directly and cache their download stores with lockfile-based keys.
Grant only repository read access. Cancel superseded runs for the same ref.
No service containers or secrets are required: existing live-test opt-ins remain
off. Backend warning handling continues to fail socket leaks.

## QA provenance and evidence (2026-10-15, #766)

The sponsor requested in-repository QA tracking. A third dependency-light job
validates the imported catalog, concrete cases and append-only run ledger, then
runs its standard-library regression tests. It checks definition-ID evolution
and refuses modifications or deletions of previously committed run records.

The existing backend/frontend test gates additionally emit JUnit. Always-run
reporting steps attach exact checkout commits, test-definition fingerprints,
workflow run/attempt and actual suite outcomes. They preserve raw reports and
sanitized manifests as official `upload-artifact@v4` artifacts for 90 days.
Missing/empty reports are blocked, never passing; skips remain skips. Test-step
failures retain their failure even when evidence upload succeeds. No catalog
area or manual case receives an inferred pass from a broad suite.

See [QA tracking](../qa/README.md) for case definitions, manual/live records and
version queries. This adds reporting to the accepted CI design; it changes
neither product behavior nor the existing offline/live opt-ins.

Four workers bound memory on shared developer machines; CI uses two workers on
its smaller runners. `PYTEST_ADDOPTS` or an explicit `-n` overrides the local default.
The test-runtime isolation and security criteria are documented in
[the runtime guide](../guides/backend-test-runtime.md). Dependency-light smoke
scripts and the remaining harness work still belong to OD-6.

The agent contracts are protected by the session's explicit instruction. Their
stale CI/test-command wording is proposed in the PR for owner approval, rather
than edited as part of this change.

## Path-filtered lightweight PR CI, private LAN offload, and releases (2026-12-12, #1107)

Running the full backend and frontend test suites unconditionally on every PR
push and again on every `push` to `main` consumed ~11.4 billed runner-minutes
and 7–10 minutes of wall-clock time per run, including on docs-only PRs, while
leaving `sandbox_runner/`, root `tests/`, and Docker Compose configs unchecked.

Per sponsor direction:

- **Path-filtered lightweight PR CI:** A `changes` job uses `git diff --name-only`
  (official actions only) to run only affected lanes on non-draft PRs:
  - `backend` (`backend/`, `contracts/`): Ruff lint + format + `.mypy_cache`-cached `mypy app`.
  - `frontend` (`frontend/`, `contracts/`): ESLint + `pnpm typecheck` (`gen:api && tsc --noEmit`) + `vite build` (without duplicating `typecheck`).
  - `sandbox-runner` (`sandbox_runner/`, `sandbox_exec/`): Ruff + all security-critical runner pytest suites.
  - `infra` (`tests/`, `docker/`, `docker-compose*.yml`, `.env.example`, `scripts/`): all root `tests/test_*.py` + `docker compose config` validation.
  - `qa-tracking` (`docs/qa/`, `qa/`, `scripts/qa_tracking.py`, `tests/test_qa_tracking.py`): catalog/ledger validation + tracking tests.
  - Docs-only PRs skip all heavy lanes. Automatic duplicate `push` to `main` runs are removed.
- **On-demand full suite:** Manual `workflow_dispatch` (`full_suite=true`) runs
  the full offline `pytest -n auto` and `vitest` suites and retains JUnit QA
  provenance artifacts for 30 days (skipping provenance on cancelled runs via
  `!cancelled()`).
- **Private LAN test offload (never a public self-hosted runner):** Heavy local
  test suites can be offloaded to one or more developer-owned LAN machines via
  `scripts/test_offload.py`, configured exclusively in a git-ignored
  `.env.offload.local` file (template: `.env.offload.example`). The runner
  enforces private-network addresses by default, excludes `.env*` secrets from
  sync archives, and falls back to local execution when no offload host is
  reachable. Public repositories must never attach self-hosted GitHub Actions
  runners.
- **Tag-triggered Releases & GHCR Packages:** `.github/workflows/release.yml`
  runs only on `v*` tags (or manual `workflow_dispatch`) to build and publish
  versioned container images to `ghcr.io` and create a GitHub Release with image
  digests and `docker-compose.release.yml` — zero per-PR Actions overhead.
