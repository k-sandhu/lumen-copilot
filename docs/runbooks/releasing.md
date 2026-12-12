# Releasing Lumen Copilot

Lumen Copilot follows a **deliberate, QA-gated release cadence** — never per-push releases and never blind calendar releases. A release is cut only after a coherent wave of changes on `main` has passed full automated verification and a live QA check.

## Why QA-gated releases (instead of per-push or fixed weekly)

- **Not per-push:** With AI agents merging frequent PRs, tagging every push creates noisy release history, builds four Docker images repeatedly, and blurs tested checkpoints with in-flight changes.
- **Not blind weekly:** A fixed calendar schedule risks cutting a release mid-wave or before a regression has been QA-checked.
- **Release when verified:** Cut a release once a meaningful milestone or wave of features is complete, the full offline suite is green, and a live smoke/QA pass confirms no open P0/P1 regressions.

## Versioning (SemVer)

- `v0.X.0` — Verified wave of new features or architectural milestones.
- `v0.X.Y` — Focused bug-fix or security patch on top of an existing minor release.
- `v1.0.0` — Reserved for when the public API and deployment contract are declared stable.

## Pre-release checklist

1. **Confirm `main` is clean and triage-clear**
   - No open P0/P1 `type:bug` issues blocking the release scope.
   - `git fetch origin main` and verify the exact target commit SHA.
2. **Run the full offline test suite**
   - Preferred (prioritizes your private LAN offload laptop, falls back locally; see [local-test-offload.md](local-test-offload.md)):
     ```bash
     python scripts/test_offload.py all
     ```
   - Or trigger the full GitHub Actions suite on demand (also retains JUnit QA provenance for 30 days):
     ```bash
     gh workflow run ci.yml -f full_suite=true
     ```
3. **Run a live Docker Compose smoke / QA pass**
   - Boot the stack against `main` (`docker compose -f docker-compose.yml -f docker-compose.fast.yml up -d --build`) and verify core user flows (auth, upload/ingest, grounded chat citations, search, admin/tools).
   - Record the pass in `qa/runs/` per [`docs/qa/README.md`](../qa/README.md).

## Cutting the release

Create and push an annotated SemVer tag pointing at the verified `main` commit:

```bash
git fetch origin main
git tag -a v0.2.0 origin/main -m "Lumen Copilot v0.2.0"
git push origin v0.2.0
```

Pushing a `v*.*.*` tag automatically triggers [`.github/workflows/release.yml`](../../.github/workflows/release.yml):
1. Builds and pushes versioned container images to GHCR (`ghcr.io/k-sandhu/lumen-copilot-{backend,frontend,sandbox-runner,sandbox-exec}`) with OCI source labels and immutable SHA-256 digests.
2. Publishes a categorized GitHub Release (configured by `.github/release.yml`) with the image digest table, quickstart snippet, and `docker-compose.release.yml` attached.

## Post-release verification

- Confirm the **Release & Packages** workflow succeeded (`gh run list --workflow release.yml --limit 1`).
- Confirm the release page and `docker-compose.release.yml` asset are live (`gh release view v0.2.0`).
- Spot-check pulling the published release stack:
  ```bash
  LUMEN_VERSION=v0.2.0 docker compose -f docker-compose.yml -f docker-compose.release.yml config -q
  ```
