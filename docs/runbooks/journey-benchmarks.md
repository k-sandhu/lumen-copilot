# Runbook — Journey and ingestion benchmarks

The on-demand benchmark for [#950](https://github.com/k-sandhu/lumen-copilot/issues/950) follows [spec 0036](../specs/0036-journey-benchmarks.md). It uses synthetic content, fixture transport and an isolated ingestion database. It makes no model-provider calls. Keep the resulting measurements associated with the runtime, fixture version, viewport and concurrency tier.

## Browser

From `frontend/`, install the locked dependencies and the pinned Chromium revision in a benchmark-owned cache.

```powershell
pnpm install --frozen-lockfile
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path (Get-Location) 'test-results/browser-cache'
pnpm exec playwright install chromium
$env:LUMEN_JOURNEY_BENCHMARK = '1'
pnpm exec playwright test --config playwright.journey.config.ts --output test-results/journey-a
pnpm exec playwright test --config playwright.journey.config.ts --output test-results/journey-b
```

The configuration opens its own loopback-only Vite server on port 43150 and fails if the port is occupied. It does not reuse another server. The test runs serially on desktop and narrow viewports with separate browser contexts. Cold entry opens the Assistant at `/chat` in a fresh context. Warm entry opens a new composer in the already-loaded application.

The JSON artifact path is printed at the end of each run. Each case measures user input to a visible or usable milestone, with one browser animation frame at the visibility boundary. The harness records local observer time, including Playwright action and assertion overhead. Fixture-side transport duration is timed separately. The artifact captures no network bodies, source text or connection URLs. A failed check records its outcome and leaves cases that could not start visible as unrun.

## Ingestion

From `backend/`, use the locked dev environment. The runner uses production ingestion and permission-aware read-back, with mocked object storage, search synchronization and embeddings. It allocates its own SQLite database and destroys it on exit or interruption.

```powershell
uv sync --locked --extra dev --python 3.12.5
New-Item -ItemType Directory -Force ../frontend/test-results | Out-Null
uv run --locked --extra dev python -m tests.eval.journey_ingestion ../frontend/test-results/ingest-c1.json --concurrency 1 --copies 2
uv run --locked --extra dev python -m tests.eval.journey_ingestion ../frontend/test-results/ingest-c2.json --concurrency 2 --copies 2
```

Each tier processes the same 2 KiB and 32 KiB files. Queue time is time spent waiting to enter the local scheduler semaphore. The application span covers the ingestion task. Read-back checks the committed ready state, refreshed fixture index, readable passage and exclusion of a second tenant member without grants. Throughput describes only this fixture. CPU time covers the benchmark process. Memory measures its peak traced Python heap and may differ from process RSS.

## Report and compare

From `backend/`, give the reporter a trace to summarize, or two traces to compare.

```powershell
uv run --locked --extra dev python -m tests.eval.journey_metrics PATH_TO_TRACE
uv run --locked --extra dev python -m tests.eval.journey_metrics BASELINE_TRACE CANDIDATE_TRACE
```

The summary reports successful-pair latency using nearest-rank p50, p95 and p99, with the eligible sample count and per-journey failures. With one sample all three percentiles are the same observation. Repeat the exact workload when comparing configurations. The comparison requires the same workload and attempted IDs, and it reports paired candidate-minus-baseline deltas and sample variance. A speedup qualification requires complete coverage, verified cleanup and no loss of a baseline success. Compare concurrency-tier throughput summaries side by side. Pair separate configurations at the same tier.

Token usage and billed cost remain null when a fixture supplies no measured usage or pricing. The reporter supports measured totals across attempts, including unsuccessful requests, and divides complete spending by the number of successful tasks. The [chat-latency harness](chat-latency-harness.md) independently measures a real producer and transport. Its timings exclude browser rendering. The synthetic ingestion measurement begins when the workload accepts fixture bytes. Production HTTP uploads, broker contention and distributed index latency require a separate environment.

## Reference fixture run

Two runs on the same local Windows checkout and the same code exercised all 18 planned browser cases each. All attempts passed, and both runs confirmed browser context teardown and the fixture boundary. Browser run A took 26.86 seconds and B took 23.16 seconds. Across 18 matched observations, the mean B-minus-A delta was −79.98 ms and the sample variance was 371,023 ms². Each viewport-and-journey bucket had one observation per run. The paired delta describes repeat-run variation on this machine.

Both local ingestion tiers produced four searchable documents with verified access checks and cleanup. Neither run observed timeouts, billed cost or token totals.

| Concurrency | Searchable / attempted | Documents/min | CPU seconds | Peak Python heap | Queue p50 / p95 / p99 |
|---|---:|---:|---:|---:|---:|
| 1 | 4 / 4 | 19.87 | 7.95 | 31.57 MB | 799 / 1,989 / 1,989 ms |
| 2 | 4 / 4 | 22.02 | 8.16 | 31.84 MB | 0.04 / 1,293 / 1,293 ms |

These are small observations from one workstation. The high percentiles represent the slowest queued sample in each tier.
