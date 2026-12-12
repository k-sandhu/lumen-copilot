# Spec 0033 — Agent-controlled passage ranking

**Tracking:** [#951](https://github.com/k-sandhu/lumen-copilot/issues/951).

[ADR-0003](../architecture/0003-application-stack.md) calls for cross-encoder reranking before context assembly. [ADR-0010](../architecture/0010-dedicated-text-search-engine.md) defines OpenSearch hybrid search and authoritative Postgres hydration.

## Agent tool behavior

Both `search_passages` and its legacy alias `search_text` accept an optional boolean `rerank`. Omission or `true` asks to rerank. `false` returns the ordinary hybrid results and makes no rerank call. Other argument, scope and result shapes stay the same. REST search continues to use the existing hybrid path.

Each invocation runs the one search query supplied by the agent. The agent can use the original wording, search separately for different interpretations, or supply a query with combined terms. The server creates no alternative queries and performs no hidden searches. Existing per-turn tool limits apply to repeated invocations.

## Permissions, ordering and budget

[Spec 0004](0004-security-and-domain-invariants.md) applies before engine search, before sending passage text to a scorer and again before exposing the ranked or fallback order after a scorer call. Honor existing source, collection and document scope, including empty effective scope. Passages follow the existing engine ACL and authoritative SQL hydration. Refresh group membership, current access and exact evidence immediately before and after scoring. Drop changed or revoked passages.

Deduplicate repeated chunk IDs or the same document and exact character range before scoring. Preserve the first source object with original text, offsets, provenance and hybrid score. Related or overlapping ranges and identical text at distinct source coordinates can represent distinct evidence. Score at most 20 candidates with one cross-encoder batch and one second of additional model time. Composition may lower either bound. The scorer receives at most 2,000 characters per passage and skips queries longer than 512 characters. Require a finite score for every submitted passage in input order. Sort by descending score with original-rank ties, then append any unscored candidates.

Use the existing model-gateway boundary. An absent scorer, elapsed deadline, rejected response or typed dependency failure yields the original hybrid order. If a call was attempted, apply the same refreshed ACL and exact evidence checks to that fallback. Caller cancellation propagates. Emit only a content-free fallback reason in operations logs. Use the existing single retrieval audit per tool invocation. An injected test scorer exercises the boundary. This change provisions no provider and activates no rerank model. Model routing and usage attribution need verification before production activation.

## Comparison protocol and release decision

Use the same principal, scope, result window and metrics for each arm. Evaluate the original query, agent-authored alternative queries and agent-authored combined terms separately, with reranking on and off. Report Recall@k, nDCG@k, MRR, answer support, p95 and billed cost per task on multilingual and ambiguous holdout queries. A frozen fixture run demonstrates mechanics. Its answer-support proxy measures coverage of annotated evidence, and its latency and cost apply to that fixture run. Genuine generation support, latency and usage remain unmeasured until an authorized model-backed run. Keep production on hybrid until the model comparison and release decision exist.

### Frozen fixture results

The fixture covers six tasks across Spanish, French, Japanese, English, German, and Arabic, including ambiguous questions. Each task runs in six conditions. SQLite serves the permissioned rows. Frozen hybrid hit lists and scorer responses stand in for OpenSearch and model inference. The same candidate window of 20 and metric cutoff of 2 apply across conditions. Answer evidence is the fraction of tasks with every annotated supporting passage in the first two results. MRR uses the returned rank list. The per-condition p95 uses nearest rank on six local timings.

| Agent query | Rerank | Tasks | Recall@2 | nDCG@2 | MRR | Answer evidence@2 | Local p95 (ms) | Billed USD/task |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Original | Off | 6 | 0.333 | 0.168 | 0.528 | 0.000 | 8.34 | 0.00 |
| Original | On | 6 | 0.917 | 0.879 | 1.000 | 0.833 | 20.65 | 0.00 |
| Alternative | Off | 6 | 0.750 | 0.878 | 1.000 | 0.667 | 8.91 | 0.00 |
| Alternative | On | 6 | 0.833 | 0.794 | 0.833 | 0.833 | 23.53 | 0.00 |
| Combined | Off | 6 | 0.917 | 0.971 | 1.000 | 1.000 | 5.71 | 0.00 |
| Combined | On | 6 | 0.833 | 0.773 | 0.833 | 0.833 | 16.89 | 0.00 |

Run from `backend/` with:

```powershell
uv run --locked --extra dev pytest -n 0 -s tests/retrieval/test_ranking_experiment.py -k frozen_holdout
```

The mixed scores show that the comparison records regressions as well as gains. A six-task fixture with fixed responses provides no estimate of model quality or provider p95. There were no paid model calls. The production decision remains hybrid pending approved scorer routing and a model-backed holdout with generated-answer support, end-to-end p95, and attributable billed cost.
