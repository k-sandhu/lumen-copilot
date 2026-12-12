# Spec 0036 — Synthetic journey and ingestion benchmarks

Tracking [#950](https://github.com/k-sandhu/lumen-copilot/issues/950), part of [#948](https://github.com/k-sandhu/lumen-copilot/issues/948). This is an on-demand measurement harness. Existing [permission and audit invariants](0004-security-and-domain-invariants.md), [search readiness](0020-search-readiness.md), [cancellation semantics](0028-cancellation-lifecycle.md) and [telemetry boundaries](../architecture/0027-llm-observability-phoenix-and-metrics.md) govern its test cases.

## Workloads and observations

The synthetic browser cases use the production UI, a harness-owned loopback browser server and local request and stream fixtures. Measure cold and warm application entry, a submitted search reaching a usable result, send through first visible answer, rendered tool completion, final render, opening a citation, stopping a stream and recovering with the next submission. Observe browser usability before ending each sample. Label local browser timing and the fixture-side transport clock separately. Retain opaque case and attempt IDs, milestones, duration and outcome. Keep text, credentials and URLs out of measurement artifacts.

The ingestion load case varies fixed synthetic file sizes and concurrent worker limits. Run the production ingestion task using isolated storage, a disposable SQLite database, deterministic embeddings and a test search store. An eligible document must commit `ready`, publish visible chunks, and satisfy searchable-content and permission checks. Attribute queue time to the local workload scheduler and ingestion duration to the task. Record process CPU and measured memory with scope labels. Close all fixture resources and verify cleanup after success, failure or a cancelled run. Report fixture throughput with its environment, source byte count and concurrency.

## Reports and comparison

Version the report envelope and its workload definition. Reconcile expected and observed attempts using case and attempt IDs. Keep failures, timeouts and incomplete coverage visible. Report p50, p95, p99, eligible sample counts and failure counts per journey. Include wall time, documents and successful tasks per minute, queue timing, token usage and billed cost per successful task only where the observations support those measures. Unknown usage or cost remains unknown. Label fixture and real timings by source with separate provider, application, transport and browser observations. Never derive a phase by subtracting events on different clocks.

Compare matching versioned workloads with paired per-attempt outcomes and observed variance. If a candidate drops required evidence, loses access checks or fails an attempt that the baseline passed, its shorter duration cannot qualify as a speedup. Cleanup and measurement failures remain explicit. No production load, vendor changes, thresholds or release decisions arise from this harness.
