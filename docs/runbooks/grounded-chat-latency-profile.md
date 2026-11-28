# Grounded-chat latency investigation (#802)

This investigation preserves the configured model/provider, the five-sample
HTTP/WebSocket grounding assertions, and the original <2s median/30s error
budgets. It does not claim a performance repair or a passing gate.

## Baseline and provenance

The baseline ran on `19dec232f944b8c4dacce1e60254cd5a1be56c77` in a fresh
Python 3.12.5 process on Windows, with pinned LiteLLM 1.55.9, OpenAI 2.43.0 and
HTTPX 0.27.2. Root-owned disposable PostgreSQL16, Redis7.4 and OpenSearch2.19.1
ran under an isolated WSL engine. OpenSearch used a QA-only loopback forward;
the authenticated ASGI HTTP/WebSocket client ran in-process over real Redis.
A quiet slot excluded other builds, suites and provider probes.

The existing default chat registry entry was
`openrouter/inclusionai/ling-3.0-flash`; embeddings used
`openai/nvidia/nemotron-3-embed-1b:free`, 2048 dimensions. Interactive timeout
was 25s, provider timeout 60s, prompt caching enabled. No model/provider setting
was overridden. These are this run's configured routes, not a measurement of
the runbook's historical Haiku example. Upstream serving region and network
conditions were not controlled or inferred.

The external timing-only pytest plugin wrapped gateway stream/embedding,
retrieval, runtime phase and publish boundaries, plus the existing per-answer
harness helper. It retained original calls and assertions. It recorded no
prompts, passages, vectors, credentials, cache keys or provider error text.
Its SHA256 was
`573360cdbd6640d8497ffa2cd1c9de7451225cc7fecc09f42df336200e2ec8d2`.
The [safe baseline artifact](../../qa/reproductions/profiles/802-baseline.json)
retains every sample, stage duration and runtime context. Raw private diagnostics
must not be pasted into issues or PRs.

| Sample | Process | Client TTFT | Model tool-selection turn | Retrieval (embedding included) | Model synthesis turn |
|---|---|---:|---:|---:|---:|
| 1 | cold | 5.589s | 3.839s | 0.675s (0.358s) | 1.050s |
| 2 | warm | 2.802s | 1.441s | 0.037s (0.001s) | 1.321s |
| 3 | warm | 2.405s | 1.097s | 0.078s (0.001s) | 1.228s |
| 4 | warm | 2.574s | 1.210s | 0.040s (0.002s) | 1.281s |
| 5 | warm | 2.852s | 1.179s | 0.077s (0.001s) | 1.572s |

All five passed the unchanged exactly-one retrieval/nonempty passage/citation
checks. Median TTFT was **2.802s: FAIL** against <2.000s. Model-turn durations
include their entire stream; they overlap the first-token boundary and must
not be summed as an exact decomposition of client TTFT. Retrieval embeds the
query, checks current permissions, queries OpenSearch and rehydrates permitted
Postgres passages. Warm query embeddings hit the existing tenant-scoped cache.
Preparation took 37–66ms. Removing all measured warm retrieval time could not
recover the approximately 0.8s median gap.

## Protocol findings and scope

The observed two model calls are the existing ADR-0016 agentic protocol:
tool selection produces a governed retrieval call; synthesis consumes its
permissioned evidence. No extra model call was observed. Replacing the first
call with unconditional retrieval or a classifier would change behavior and
needs a separately specified decision; it is not an equivalent optimization.
The pinned LiteLLM OpenRouter adapter already caches its AsyncOpenAI client;
connection reuse must be measured rather than assumed missing.

The current gateway grants explicit cache directives only to known OpenRouter
OpenAI/Anthropic families. The configured Ling family receives neither. The
accepted ADR-0016 session-affinity amendment is tracked separately by #763;
implementing it is not evidence that it recovers this latency gap. Each harness
sample creates a new conversation, so affinity could stabilize the two calls
within that conversation but cannot establish cross-conversation cache warmth.

No timing, quality, permission or audit assertion may be weakened to close #802.
A provider/model choice, different retrieval protocol or budget change requires
an explicit decision before implementation. Retain this failing baseline even
if a later independent run passes; provider variance is not a controlled repair.

## HTTP timing diagnostic (same source, no repair)

A second quiet, fresh-process run retained all five original grounded/cited
cases and failed the same budget: **median 2.382s**. Its timing-only plugin
SHA256 was
`ff6cdfd47e904a7f0bcf334b240f0310766323bb998422dced82bda2d6452a08`.
The [network artifact](../../qa/reproductions/profiles/802-network.json) includes
all samples and per-turn SDK reuse/attempt counts, TCP+TLS durations and
request-body-complete to response-header timing. A trace callback recorded
whitelisted event names and timestamps only; no headers, bodies or connection
identifiers were recorded or overridden.

| Sample | Process | Client TTFT | Model turn 1 | Model turn 2 |
|---|---|---:|---:|---:|
| 1 | cold | 3.271s | 1.489s | 1.138s |
| 2 | warm | 2.382s | 1.162s | 1.115s |
| 3 | warm | 2.434s | 1.233s | 1.186s |
| 4 | warm | 2.205s | 1.031s | 1.135s |
| 5 | warm | 2.348s | 1.051s | 1.160s |

Every chat SDK-client resolution reused an existing object. The cold first turn
made two HTTP attempts; the first did not complete response headers. Its raw
error was not captured by the timing plugin, so the cause is not inferred.
Warm turns each opened TCP+TLS (63–76ms), but request-to-response-header wait
was approximately 0.69–0.89s. Adapter work before send was 13–23ms. Even removing
both measured handshakes could not recover the 0.382s median gap. Differences
between this and the first baseline are uncontrolled provider/network variance,
not an improvement caused by instrumentation.

### Bounded local keepalive proof

`qa/reproductions/openai_sse_keepalive.py` runs against its own synthetic
loopback HTTP/1 server and never reads provider settings or calls a provider.
It serves legal chunked SSE whose HTTP tail arrives 30ms after `[DONE]`.
With the same client reused for two requests, pinned OpenAI 2.43.0 used two TCP
connections; a fully consumed HTTPX control used one. Both clients and the
server are closed before exit. Run it with the backend's pinned environment:

```powershell
backend/.venv/Scripts/python.exe qa/reproductions/openai_sse_keepalive.py
```

This proves that stopping at the SSE terminal can lose HTTP keepalive when a
transport tail remains unread. It does not prove the cause of connection churn
on the real provider, nor justify draining private SDK internals in production.
Cancellation/error paths must release upstream resources promptly; a drain
workaround could change those semantics and still cannot close the measured gap.
No SDK-drain workaround is included.

## Decision options

1. Preserve the current Ling route and two-call agentic protocol. The two
   complete five-sample runs above remain failing evidence; there is no proven
   local repair that meets the target, and no green claim or budget waiver.
2. Complete the separately specified #763 cache-affinity work and measure its
   effect independently. It is an existing approved mechanism, but no measured
   latency improvement is assumed here.
3. Compare the shipped FAST route `openrouter/anthropic/claude-haiku-4.5` under
   #490's existing evaluation policy. An explicitly labelled child-process
   benchmark may add it as the ephemeral default registry entry while preserving
   the key/provider, embeddings and original five quality/timing assertions.
   This does not edit `.env`, the application's registry, existing sessions or
   the Ling baseline, and does not repair Ling. A real default change requires
   the RAG bank accuracy evidence mandated by #490 and an explicit decision.
4. Changing the retrieval protocol, choosing another production model/provider,
   or changing the target requires a separate documented product decision.
   None is silently introduced by this investigation.

## Labelled Haiku comparison: incomplete validation, no recommendation

An authorized comparison used the shipped Haiku4.5 FAST entry as an ephemeral
child-process registry default, keeping the same provider key, embeddings,
settings and original five-sample assertions. Source remained `19dec232`.
No `.env`, application registry or existing session was changed. Instrumentation
SHA256 was
`e33c39eaccd1371122ca0ec3e4506625e8ff5aaf660512860b439b729d3402bc`.
The [complete comparison artifact](../../qa/reproductions/profiles/802-haiku-comparison.json)
retains every observed sample and its failure context.

| Sample | Process | Observed first delta | Model turn 1 | Model turn 2 |
|---|---|---:|---:|---:|
| 1 | cold | 2.001s | 2.851s | 1.016s |
| 2 | warm | 3.023s | 1.862s | 1.092s |
| 3 | warm | 3.159s | 2.078s | 1.073s |
| 4 | warm | 3.226s | 2.008s | 1.089s |
| 5 | warm | 1.242s | 1.953s | 1.124s |

Each sample returned through the original exactly-one retrieval/nonempty
passages/citation gate. However, strict teardown failed with the known
`PytestUnraisableExceptionWarning`/`ResourceWarning` before the harness's
post-context terminal, non-retraction and timing checks. Its observed first-delta
median (3.023s) is therefore **not a certified grounded-answer TTFT**: a first
speculative delta could later be retracted. No validation was bypassed or warning
suppressed to obtain a number. This run provides no evidence to recommend a
production model change and is not a fix for Ling. Integrated #801/#803 live
verification remains necessary. No further provider runs were made.

## Repeating the profiling safely

The portable process-only plugin is
`qa/reproductions/chat_latency_profile.py`. Its implementation preserves the
external diagnostic hooks above while replacing the original private absolute
output path with an explicit option. Its source hash therefore differs from the
recorded original instrumentation hashes. It is inactive unless an output path
is explicitly supplied. Configure disposable stores and private provider settings
through the existing Settings/environment path, then from `backend/`:

```powershell
$env:PYTHONPATH = '../qa/reproductions'
$env:RUN_LIVE = '1'
$env:LATENCY_ASSERT = '1'
$env:LATENCY_SAMPLES = '5'
python -m pytest tests/eval/test_chat_latency_live.py -k time_to_first -n 0 -o addopts= -q -s -p chat_latency_profile --latency-profile-output <private-output.json>
```

Keep the default 2s/30s budgets and use a fresh process. The plugin records
whitelisted transport events, SDK reuse booleans and stage timings only; its
output is diagnostic and does not replace any original harness assertion.
Do not publish the harness's raw provider diagnostics or run concurrent suites
while collecting timing evidence. The pure ASGI client and real Redis remain
the measurement boundary; no browser-render or public-internet RTT claim is made.

## Resumed current-main attempt (2026-11-24): blocked before sampling

The first resumed run used source `ccde79a4efaf4cadca146470238d390f75643401`,
the evidence-only branch rebased onto main
`1a566cb3e6c3da37a6aa5b382c114c3c2d8eb5c4`. Production code and the original
live harness were unchanged from that main. The
[sanitized artifact](../../qa/reproductions/profiles/802-resumed-baseline-20261124.json)
records source/instrumentation hashes, runtime configuration and the complete
attempt outcome. Existing private provider settings and inherited credentials
were preserved; only disposable datastore endpoints were overlaid.

The entire original file ran with `RUN_LIVE=1`, `LATENCY_ASSERT=1`,
`LATENCY_SAMPLES=5`, `-n 0 -o addopts=`, and unchanged 2s/30s budgets.
Both tests failed during golden-corpus seed embedding, before any answer sample
began, with the gateway's typed `LlmProviderError` mapping an `APIError`.
Pytest reported **2 failed in 25.88s**. There are **zero completed samples and
no TTFT median**; this is neither a timing failure nor a passing latency gate.
The configured chat route remains Ling3.0Flash and embeddings remain
Nemotron3Embed1B free / 2048 dimensions. No model or provider was substituted.

One separately authorized diagnostic called that same embedding gateway once
with synthetic text, preserving its 60s provider timeout and adding a 65s outer
bound. It timed out before an upstream exception reached the mapping seam;
there is no numeric HTTP status or evidence to identify a credential or model
availability problem. The timing gate was not retried. Completion of the
existing embedding route is a prerequisite for a
meaningful current baseline; no measured local performance repair is yet
justified by this attempt.

A subsequent authorized non-inference check used OpenRouter's documented
[`GET /api/v1/embeddings/models`](https://openrouter.ai/docs/api/api-reference/embeddings/list-embeddings-models)
once from the same host, without automatic retries. The configured embedding
base matched HTTPS OpenRouter with no query. The catalog returned **HTTP 200 in
0.547s**, and contained the configured embedding model. This narrows the failure:
ordinary catalog connectivity and advertised model presence work, but neither
proves that embedding inference completes or that the account can use the route.
No credential failure, model retirement or chat-route latency is inferred.

A final separately authorized same-route synthetic gateway call instrumented
only the gateway-owned HTTPX client's original send and whitelisted transport
timings. Exactly one dispatch reached the expected OpenRouter host and returned
**HTTP 410**. TCP/TLS, response headers and body EOF completed normally; send to
return took **0.210s**, and request-body completion to response headers took
**0.077s**. There was no transport exception or retry, and owned clients closed.
No response body, credential, input or vector was inspected or retained by the
instrumentation. This distinguishes the observed inference-route failure from
host connectivity or an HTTP client waiting indefinitely for its response. The
catalog listing does not prove that the inference route is usable. It does not
establish a failure of the chat model or provide a chat-latency measurement.
The existing configured base path is `/api/v1`; the pinned OpenAI embedding
resource posts to `/embeddings`, yielding `/api/v1/embeddings`. This path check
uses existing configuration and pinned SDK source without another network call;
the timing-only trace did not retain the actual request path.

The remaining prerequisite is successful inference on the existing embedding
configuration. Substituting an embedding model/provider would change the
baseline and requires a separately documented explicit decision; it is not a
performance repair or a way to make the unchanged gate green.

The baseline emitted a LiteLLM `DeprecationWarning` at `utils.py:146`; no warning
was suppressed. No resource, unraisable or event-loop warning diagnostic was
detected. A different task briefly started two offline pytest workers during
startup and stopped them immediately; no answer sample began during or after
that overlap. All other task-owned local checks were held for the remaining run.
The isolated runtime helper removed both failed seeds' schemas, indexes and
matching pipelines and verified their absence. The gateway clients were closed.
The offline latency/gating checks separately passed **27 tests in 26.20s**.

The historical failing measurements above remain unchanged. Issue #802 and
draft PR #806 stay open: the original two-second target still requires a
complete, grounded, exact-final-source live run and a justified repair.

## 2026-11-28 QA-only alternate embedding run

On exact main `c7b464c3100fc4a5de177288ee73530f893830ef`, the original
five-sample gate completed with Ling3.0Flash for chat and a separately approved
OpenRouter embedding route for this QA run. The guard requested
`openai/text-embedding-3-large` with 2,048 dimensions, pinned OpenAI at a maximum
$0.13 per million input tokens and disabled fallback. An initial probe rejected
the response model spelling on all three SDK dispatches. The bounded follow-up
verified the exact native `text-embedding-3-large` response name and 2,048
finite values. Both fresh isolated indexes read back nine finite vectors each with
2,048-dimensional mappings. All five retrieval calls used the first seed's
index and 2,048-dimensional query embeddings. Two queries reached OpenRouter
and three reused the process-local cache.

| Sample | Query embedding | TTFT (s) | Total (s) |
| --- | --- | ---: | ---: |
| 1 | Provider, cold retrieval | 2.762 | 2.950 |
| 2 | Provider, new query | 3.299 | 3.506 |
| 3 | Cache hit | 2.134 | 2.773 |
| 4 | Cache hit | 2.699 | 2.935 |
| 5 | Cache hit | 2.551 | 2.819 |

All five met the original grounding, citation, nonempty, terminal and
zero-retraction assertions. **AC-1 failed** with a 2.699s median against
the strict <2.000s target (p95 3.191s, maximum 3.299s, total median 2.935s).
**AC-7 passed** with typed `llm_unavailable` HTTP 503 in 21.635s against the
30s cap. The run finished with one failure and one pass in 60.92s.

Tool selection took 0.952–1.269s and synthesis start to first text took
0.469–1.706s. On the three cache-hit samples, retrieval including the embedding
lookup took 41–49ms total. The two sequential Ling calls still account for most
of the warm pre-answer time. This run supplies configuration-specific evidence.
The performance repair remains open.

Each guarded dispatch, including SDK retries, reserved UTF-8 input bytes as a
conservative token bound in a persistent, transactional ledger. Across the
probes, both seeds, and queries, 24 dispatches reserved 3,276 units for a
$0.00042588 upper bound. The provider reported $0.00009035 for 21 responses;
the initial three response-name rejects are covered by the upper bound.
Both indexes and their matching pipelines returned 404 after teardown, and
the disposable database contained zero matching schemas. The existing
LiteLLM deprecation warning appeared with the repository's original warning
policy.

The [sanitized run artifact](../../qa/reproductions/profiles/802-qa-embedding-20261128.json)
includes per-sample stage timings, exact-source and helper hashes, and all
probe and launcher outcomes. The offline wire check passed with the locked
gateway/SDK stack and a mocked HTTP transport, the spend guard rejected invalid
requests and retries over the cap, and the offline latency/gating checks passed
27 tests in 8.44s.
