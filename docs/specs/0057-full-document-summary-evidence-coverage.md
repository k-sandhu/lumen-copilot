# Spec 0057 — Full-Document Summaries with Explicit Evidence Coverage

- **Issue:** [#981](https://github.com/k-sandhu/lumen-copilot/issues/981)
- **Status:** Accepted (v1: single document, synchronous, bounded)
- **Builds on:** [Spec 0004](0004-security-and-domain-invariants.md) (INV-1..INV-8), [ADR-0004](../architecture/0004-architecture-boundaries-and-adapters.md) (LLM only through `app/llm/`), the `/documents/{id}/text` read surface (#244)
- **Out of scope:** multi-document / deep-research orchestration, changes to default chat behaviour, streaming progress, persistence of summaries (zero-migration).

## 1. Purpose

Ranked passage search answers "what is the best passage for this query?" It cannot prove a summary considered the whole file: a decisive exception on the last page is simply never retrieved. This spec defines a **bounded full-read mode**: the model reads the document's ordered chunks window by window, and the response states exactly which chunks, pages/slides/sheets and revision were read — and which were not, and why.

## 2. API

`POST /api/v1/documents/{document_id}/summarize` (bearer auth). Optional JSON body:

| Field | Type | Meaning |
|---|---|---|
| `focus` | string ≤ 2000 chars, optional | A question or focus the summary should answer. |
| `max_chunks` | integer ≥ 1, optional | Lower the chunk budget for this call. Above the deployment ceiling → `422 summary_budget_exceeded`. |

Response `200 DocumentSummary`:

- `document_id`, `filename`, `mode: "full_read"`, `prompt_version`, `model`.
- `revision` — `updated_at` and `source_sha256` (from the ingestion fingerprint, `null` for legacy rows): the exact revision the coverage applies to.
- `sections[]` — `heading`, `statements[]` (`text`, `citation_chunk_ids[]`) and `citations[]` (`chunk_id`, `ord`, `char_start`, `char_end`, `snippet`, `locations[]`).
- `coverage` — `complete`, `total_chunks`, `covered_chunks`, `coverage_ratio`, `extraction_complete`, `windows_planned`, `windows_completed`, `uncovered_ranges[]` (`start_ord`, `end_ord`, `chunk_count`, `char_start`, `char_end`, `reason`, `locations[]`) and `sections[]` (per page/slide/sheet: `kind`, `name`, `number`, `char_start`, `char_end`, `status` ∈ `covered|partial|uncovered|no_text`).
- `synthesis_status` ∈ `synthesized | fallback | empty`, `usage` (`model_calls`, `prompt_tokens`, `completion_tokens`), `elapsed_ms`.

## 3. Algorithm (bounded map → reduce)

1. **Visibility first** through the retrieval permission chokepoint (`get_permitted_document`) — the same mode-split predicate every read uses.
2. **State gates:** status ≠ `ready` → `409 document_not_ready`; a ready document with no chunks → `409 document_not_summarizable`. No configured model route → `503 llm_unconfigured`. All three are checked only after visibility, so they never disclose existence (INV-1/INV-2).
3. **Plan:** chunks in `ord` order are packed into windows of at most `DOCUMENT_SUMMARY_WINDOW_CHARS` characters. At most `min(max_chunks, DOCUMENT_SUMMARY_MAX_CHUNKS)` chunks and `DOCUMENT_SUMMARY_MAX_WINDOWS` windows are planned. Every chunk past the budget is uncovered with reason `budget_exhausted`.
4. **Map:** each window is one `LLMGateway.chat` call (at most `DOCUMENT_SUMMARY_CONCURRENCY` running at once, output capped at `DOCUMENT_SUMMARY_MAX_TOKENS`). Passages are numbered `[n]` and the model must answer with lines that cite them. A window counts as **covered** only when its call returns in time with `finish_reason ≠ length`. Otherwise every chunk in it is uncovered: `model_error`, `output_truncated` or `deadline_exceeded`. The deadline is `DOCUMENT_SUMMARY_TIMEOUT_SECONDS` for the whole request. A truncated window's notes are discarded.
5. **Reduce:** one call turns the cited notes into `## Heading` sections whose statements cite note numbers. These map back to chunk ids. If the reduce call fails, times out, truncates or produces nothing citable, the sections are built from the window notes instead (`synthesis_status: fallback`). If there are no cited notes at all, sections are empty (`synthesis_status: empty`).
6. **Permission re-check:** visibility is checked again after the model calls. If access was lost mid-run, the request fails with 404 and no summary is returned.

## 4. Invariants

- **INV-1/INV-2:** cross-tenant, other-user or ACL-excluded document → `404` (never 403), with a durable `permission.denied` audit via the `DocumentSummaryService` denial guard. Only the permitted document's own chunks are ever sent to the model, so no excluded text can enter a summary.
- **INV-3:** every statement cites at least one chunk. Every citation is a real chunk of *this* document that was in a **covered** window. Uncited lines and out-of-range markers are dropped, not rendered.
- **INV-4:** unauthenticated → `401`.
- **INV-6:** every successful run emits `document.summarized`. The metadata records coverage counts, window counts, uncovered reasons, usage and `prompt_version`, never document text or the focus text. The outcome is `allowed` when any chunk was covered and `error` otherwise.
- **INV-8:** not ready → `409`; malformed body or over-ceiling budget → `422`.

**Coverage honesty (the issue's negative AC).** `coverage.complete` is `true` only when **all** of these hold:

- every chunk was covered;
- `extraction_complete` is true (the ingestion outcome is not `partial`);
- no page/slide/sheet has status `no_text`.

Budget exhaustion, deadline, provider error, truncated output, extraction gaps or permission loss can therefore never yield a claim of complete coverage.

## 5. Bounds (deployment configuration)

| Setting | Default | Range |
|---|---|---|
| `DOCUMENT_SUMMARY_MAX_CHUNKS` | 400 | 1–5000 |
| `DOCUMENT_SUMMARY_WINDOW_CHARS` | 12000 | 500–200000 |
| `DOCUMENT_SUMMARY_MAX_WINDOWS` | 12 | 1–100 |
| `DOCUMENT_SUMMARY_MAX_TOKENS` | 800 | 1–8000 |
| `DOCUMENT_SUMMARY_TIMEOUT_SECONDS` | 90 | (0, 600] |
| `DOCUMENT_SUMMARY_CONCURRENCY` | 4 | 1–16 |

## 6. Deferred

- A benchmark of supported-claim recall, elapsed time and cost against ranked retrieval, on long files, repeated headings, conflicting passages and a decisive last-page exception, is tracked as a follow-up. v1 returns `elapsed_ms` and `usage` on every response so that comparison can be run.
- Multi-document selections, persisted or cached summaries, and streaming progress.
