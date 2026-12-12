# ADR-0039 — Task planning and single-lane workers

- **Status** Proposed for independent review
- **Date** 2026-12-11
- **Issue** [#1056](https://github.com/k-sandhu/lumen-copilot/issues/1056) under [#1051](https://github.com/k-sandhu/lumen-copilot/issues/1051)
- **Builds on** [ADR-0011](0011-assistant-and-agent-runtime.md), [ADR-0014](0014-web-search-provider.md), [ADR-0016](0016-context-engine-and-cache-first-prompting.md), [ADR-0018](0018-sub-agent-orchestration.md), [ADR-0024](0024-agent-tool-contract-v2.md), [ADR-0027](0027-llm-observability-phoenix-and-metrics.md), [spec 0004](../specs/0004-security-and-domain-invariants.md) and [spec 0028](../specs/0028-cancellation-lifecycle.md)

## Decision boundary

Extend the existing answer runtime with an optional lead-owned checklist
and same-answer delegation at depth one. Ship planning independently of
worker execution. Ordinary one-hop answers use the existing tool path.

This ADR decides the policy extensions to ADR-0018. [#427](https://github.com/k-sandhu/lumen-copilot/issues/427)
retains ownership of its retrospective corrections, including the committed
parent execution identity, the claim-level evidence boundary, discriminated
rehydration and input-plus-output reservation in findings 3–6. Apply those
corrections before worker execution. [#1062](https://github.com/k-sandhu/lumen-copilot/issues/1062)
owns persistence and the contract freeze. [#1042](https://github.com/k-sandhu/lumen-copilot/issues/1042)
and the [#299 scope gate](https://github.com/k-sandhu/lumen-copilot/issues/299)
remain prerequisites for worker activation. Cross-thread delegation stays
with [#1014](https://github.com/k-sandhu/lumen-copilot/issues/1014).

## 1. A durable checklist alongside backend phases

`update_plan` is a lead-only T0 orchestration tool. Tenant and assistant
policy decide whether to offer it. It changes the checklist for the
current answer without performing or authorizing the work it describes.
An answer can complete without a plan. The tool consumes the lead's
ordinary tool-call allowance.

The tool submits an ordered snapshot with **2–12** steps and the expected
revision, using zero before the first commit. Step IDs use canonical
`p1` through `p12` values assigned in order, and a committed ID remains
stable for worker linkage. Later updates may append pending steps up to
the cap. Existing order stays fixed. Each step contains only `id`,
`title` and `status`. Titles are single-line, plain-text, prospective
imperatives up to **100 characters**. At launch use a server-maintained
set of neutral operation labels, such as “Find relevant passages” and
“Compare findings”. The lead chooses the labels and sequence. Refuse
arbitrary claims, quoted data, identifiers, markup and supplemental
instructions in titles. Keep factual findings in grounded answer content.
The tool accepts no `detail` or other free-prose field.

The initial steps may be pending or in progress. The lead can start or
skip a pending step and can complete, fail or skip an in-progress step.
Completed, skipped, failed and cancelled states are terminal for their
step. The server owns cancellation and execution-terminal closure.
An unchanged accepted snapshot is idempotent. A stale revision or
illegal transition returns a typed tool refusal with no mutation.

Use committed `answer_executions` state. Compare expected revision and
execution status in one short transaction and persist the full snapshot
with the next monotonic revision. Publish a complete `event:plan`
snapshot with `executionId`, `revision` and the ordered steps after
commit, before the answer's terminal envelope. Replay uses the existing
stream `seq` and the highest committed revision for that execution.
The existing `event:step` continues to report backend phases. The
authorized message read projects `Message.plan` from the settled
execution. If the execution has no message, its owner-scoped state
retains the plan for the activity trace.

Terminal closure preserves steps already settled. On `done`, mark
unresolved steps skipped, so the plan does not claim work completed
without an explicit completion transition. On `error`, mark unfinished
in-progress steps failed and pending steps skipped. On `cancelled`,
mark unfinished steps cancelled. Commit a closing revision if anything
changed and issue it before the single terminal. Never synthesize a
success acknowledgement over a rollback.

Append orchestration tool turns and a compact acknowledgement containing
IDs, states and revision to **Segment 6**. Never edit the system,
history or tool prefix to reflect plan revisions. Tool labels are
presentation data, not instructions, evidence or capabilities. Render
plain text on the client. Denied inputs echo only a safe reason. Use
existing stream event discrimination, replay rules and Stop contract
when #1062 freezes the additive fields. [WebSocket contract](../../contracts/websocket-envelopes.schema.json) and [REST contract](../../contracts/openapi.yaml).

## 2. One explicit lane and capability set per worker

`dispatch_subagents` stays assistant-gated and off by default.
`SubagentExecutor` uses the existing runtime; workers receive no executor
seam for delegation. A runtime-created, immutable `WorkerScope` binds
the same tenant and principal, exact assistant/version and the parent's
effective collection, document, source and knowledge-mode restrictions.
Any requested subset can only narrow that scope. Preserve an explicitly
empty intersection. Re-check permission and effective scope at each read
and at lead-side rehydration.

Intersect the parent's effective tools, current tenant policy and the
exact allow-list for the one lane. Check these limits both when constructing
the offered schemas and immediately before each invocation.

| Lane | Explicit capability set | Context and release |
| --- | --- | --- |
| `corpus` | `search_text`, `search_documents`, `list_documents`, `get_document` when each is available as governed read-only corpus access | First release in [#1074](https://github.com/k-sandhu/lumen-copilot/issues/1074). No public web or SQL seam. Only the scoped objective and authorized corpus context reach workers. |
| `web` | `web_search`, plus a separately approved public-page fetch capability only when explicitly listed in the frozen lane policy | Later [#1076](https://github.com/k-sandhu/lumen-copilot/issues/1076). Start with a screened public objective and no private corpus, SQL, attachments, history or parent prompt excerpts. Apply [#1006](https://github.com/k-sandhu/lumen-copilot/issues/1006) before each outbound query and before its cache/coalescing lookup. |
| `sql` | The governed read-only SQL capability `run_sql` once declared T0/read-only for this lane and listed in its policy | Later #1076, after [#1038](https://github.com/k-sandhu/lumen-copilot/issues/1038), [#1039](https://github.com/k-sandhu/lumen-copilot/issues/1039), [#1058](https://github.com/k-sandhu/lumen-copilot/issues/1058) and [#1059](https://github.com/k-sandhu/lumen-copilot/issues/1059). Apply inherited source/view scope, the same query and data-use checks, and backend cancellation. A worker may not bypass a required approval. |

The contract freeze binds exact executable names per tool version. There
is no wildcard or implicit promotion of new T0 tools or aliases. Refuse
`read_conversation` and recall even though the lead can offer them as
T0. Exclude `mcp:*`, `update_plan`, `dispatch_subagents`,
`write_file`, `run_python`, any other T1/T2+ or approval-gated action,
and conversation memory. Strictly reject an unknown or mixed lane,
unavailable capabilities and any attempt to access a second source class
inside one worker. A lead can combine verified results from separately
scoped workers. Worker caches and transcripts are partitioned by tenant,
user, effective scope and lane, with no borrowed lead conversation prefix.

## 3. Serial orchestration and bounded DB sessions

`ToolRunner` gives `update_plan` and `dispatch_subagents` an explicit
serial scheduling classification independent of T0 metadata. Drain prior
concurrent read scopes and commit any pending plan revision before
entering the next orchestration call. Use stable preassigned ordinals to
retain order between orchestration calls in the same model turn.
A dispatch bound to a plan supplies its committed revision and
in-progress step IDs. A stale, missing or uncommitted plan reference
refuses dispatch before worker reservations, task creation or I/O.
Unplanned dispatch is permitted only under the same explicit assistant
and execution gates. No plan mutation overlaps dispatch within the answer.
Retain ordinary authorized parallel retrieval for simple work.

Admit at most **three concurrent workers** and **four total worker
starts** per answer, including failed starts after dispatch. Each dispatch
has a **30-second** wall-clock limit, overriding the generic 15-second
tool limit, clamped by the parent monotonic deadline. Each worker has at
most **20 seconds** within that dispatch. Cancellation and settlement
retain their own acknowledgement semantics beyond work time limits.

Pass one shared **four-permit semaphore per answer** through every
orchestration-related session factory. At most three permits go to
ordinary work at once. The fourth is available for terminal and control
writes. Include the lead, worker, tool-call, audit and revalidation scopes
in the same accounting. Take a permit before opening a session, release
it when the session closes, and never share an `AsyncSession` between
tasks or nest permits. Complete each short transaction before awaiting
LLM, remote work, sibling completion or user input. Apply the existing
pool and tenant admission limits across answers.

## 4. Lead-owned handles and transitive dependencies

Workers return bounded typed claim/evidence records and coverage through
the #427/#1062 seam. Accept at most **eight** claim records per worker,
with at most **three** typed evidence references per claim. Discard
unknown fields and records outside the worker's lane, execution or
scope. A worker never reads or increments the lead's
`EvidenceHandles` allocator and never returns canonical handles.
Track permitted sources actually touched separately from claims.

The lead rehydrates references through the lane's existing owner.
Use `retrieval/` for corpus passages, the public-web evidence path for
approved fetched sources, and the governed SQL/dataset authorization
path for query or artifact revisions. Validate the current principal,
effective scope and source version or revision. Validate claim support
against the surviving evidence and discard unsupported, unknown or
revoked claims before synthesis. A reference match alone does not prove
a claim. Deduplicate verified records and mint handles only in the lead's
serialized canonical store. Final answer publication still uses the
standard citation and current-permission gates.

Persist the immutable union of actually touched corpus document IDs in
`messages.source_document_ids`, including lead and worker dependencies
that were later compacted or omitted from final citations. This is
lineage metadata. Keep typed non-document dependencies in the protected
execution provenance agreed in #1062, since the existing column holds
document UUIDs. For inputs derived from other sources, retain their
transitive roots. Reload and recall recheck all dependencies. An
attempted unauthorized lookup contributes no source ID or citation to
any public projection.

## 5. Reservations, observability and cancellation

Use one atomic `AnswerBudgetLedger` shared by lead and workers. Reserve
before a completion, retry, fallback, continuation, tool invocation or
external request. Track input tokens, output tokens, model calls, tool
calls, external calls and conservative cost, with the single monotonic
answer deadline. Take the tighter answer, tenant and route constraints.
Reserve final lead synthesis capacity before granting worker slices.
At launch each worker may use at most **two model attempts and four
tool invocations** from those shared remaining allowances. A worker's
external requests consume the shared allowance, including a governed
SQL charge in the later SQL lane.

Price the full call before exposure, including the entire serialized input
and maximally permitted output. When a cost ceiling is active, reject
an unpriced `worker_model`, fallback or unbounded cost component before
calling its provider. Failure or cancellation still charges attempts
already started. Without reliable usage, hold a conservative debit until
reconciliation. Settle reservations once and return only confirmed
unused capacity. The lead uses the verified work that remains and
reports partial failure through ordinary status fields.

Redact orchestration tool arguments from public WS payloads and
telemetry. Publish counter-only worker status, owner-scoped IDs,
plan-step linkage and elapsed time. Phoenix worker spans carry
metadata and aggregate accounting, even if normal answer traces have
content capture enabled. Worker objectives, prompts, transcripts,
messages, arguments, evidence bodies and hidden reasoning stay out of
public or exported trace payloads. Attribute actual model usage to the
execution and worker in the existing usage ledger. Audit allowed and
refused transitions with stable codes and trusted identities.

Stop signals every worker through the owning execution, blocks further
dispatch and rejects late results. Wait for active tasks, adapter
cancellation and cleanup before confirming Stop. A losing worker can
no longer publish, even if a provider responds after cancellation.
Commit one `subagent.cancelled` audit for each worker actually cancelled
in an independent short session. Settle that worker's reservation once,
independently of the answer transaction's rollback. A worker that
already completed keeps its terminal state. Return the existing HTTP
**503** when cleanup or its durable bookkeeping cannot be confirmed by
the Stop timeout. The producer retains responsibility for unsettled
cleanup, and repeated Stop joins that same execution. Before confirming
the answer terminal, persist the partial and close the checklist as
required by spec 0028.

## Refusal tests and rollout

| Case | Required observation |
| --- | --- |
| Invalid plan | Counts outside 2–12, an overlong or injected title, unknown fields, reused ID or illegal status return a typed refusal and emit no plan mutation. Prefix bytes and cache keys match the comparable unplanned answer. One-hop questions generate zero plan calls in the planning benchmark. |
| Concurrent orchestration | An update and dispatch submitted together cannot allocate against an uncommitted revision. A stale dispatch creates no worker, acquires no worker session and calls no adapter. |
| Lane escape | A mixed corpus/web worker or a corpus worker asking for recall, a T1/T2 tool, MCP or delegation is refused before the handler. A document allowed to the user but excluded by assistant scope stays invisible. Later public objectives with private data stop before cache access or dispatch. |
| Grounding and revocation | Unknown refs, unsupported claims, out-of-lane evidence or access revoked between worker return and lead synthesis cannot mint a handle. Retain permittedly touched lineage, and withhold protected content on later recall. |
| Budgets and concurrency | Simultaneous reservations stay within aggregate limits. An unpriced fallback under an active ceiling never leaves the process. Exercise the four-worker total, three-worker fan-out and four-session caps and prove control writes can progress during work. |
| Stop and partial failure | A timeout or a failed worker neither falsifies success nor crashes supported work. Stop while workers are active, lose an audit attempt, deliver a late result, retry Stop and verify the 503/pending boundary followed by one settled audit per cancelled worker and one answer terminal. |

Ship the persistence, contract and accounting substrate in #1062 before
planning in [#1073](https://github.com/k-sandhu/lumen-copilot/issues/1073).
Add corpus workers in #1074 and counter-only progress in
[#1075](https://github.com/k-sandhu/lumen-copilot/issues/1075). Add web and
SQL in #1076 only after their governance prerequisites pass. Benchmark
dispatch against the single-agent path under [#948](https://github.com/k-sandhu/lumen-copilot/issues/948).
Require less than 5% unnecessary dispatch on one-hop questions, a stable
lead prompt cache prefix and measurable multi-hop coverage and support
improvement before enabling default offers.
