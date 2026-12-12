# ADR-0042 — Evidence in memory, compaction and delegated answers

- **Status** Accepted
- **Date** 2026-12-11
- **Issue** [#427](https://github.com/k-sandhu/lumen-copilot/issues/427)

## Context

A summary can repeat a revoked fact. A preference can contain instructions.
A worker can attach a real citation to a false statement. None of those
risks can be resolved by assigning a higher confidence score to the text.
The review of [context assembly](0016-context-engine-and-cache-first-prompting.md),
[memory](0017-hierarchical-memory.md) and
[delegation](0018-sub-agent-orchestration.md) also found incompatible
transaction, budget and retry assumptions.

This decision supersedes the conflicting portions of ADR-0016 §§1–6,
ADR-0017 §§2–6 and ADR-0018 §§3–5. Apply
[ADR-0039](0039-task-planning-and-single-lane-workers.md) for worker limits,
[ADR-0040](0040-governed-analytical-lineage.md) for analytical lineage and
[spec 0004](../specs/0004-security-and-domain-invariants.md) throughout.
The following sections identify the findings in #427. Adoption changes
design requirements. Runtime enforcement needs separate verified changes.

## Decision

### Personal memory and retrieval (1, 13)

Automatic learning starts off. Personal entries require an authenticated
owner and a current source. Automatic extraction accepts only the owner's
own messages written with learning enabled, limited to writing preferences
and recurring work context. Bind each job to tenant, owner, exact message
revision, purpose and consent generation. Check them before enqueue, before
model input, at commit and at use. An edit, deletion, opt-out or lost grant
invalidates pending work. Disable reads and writes for temporary chats,
including candidate lookups, jobs, related caches and usage updates.
Manual edits retain provenance. Users can inspect, correct, delete and
disable entries and inspect why a preference applied. Preserve ADR-0017's
read audit and purge obligations. A tombstone must win over a delayed write.

The only direct input from memory to answer synthesis is an allowlisted
style choice, such as a supported language or response length, mapped to
application-owned text. Validate enum membership in code. Free text,
roles, names, pasted instructions and factual preferences cannot become
style directives. A recurring work hint may narrow a private internal
retrieval query. Exclude it from the final prompt, tool transcript,
public-web queries, worker instructions, citations, diagnostics and shared
cache entries. A factual answer needs freshly authorized evidence from
the ordinary retrieval path. No surviving evidence means abstention on
that claim. A prompt instruction to ignore untrusted values is insufficient.

Use one OpenSearch service and the existing search adapter. In the shared
index require an exact keyword `corpus_kind` filter on **every** read,
aggregation, lookup, delete and reindex path, including vector and lexical
branches before ranking. Document operations require `document` and memory
operations require `memory`. Namespace storage IDs by kind. Publish a
versioned index with backfilled, validated document kinds and verified
counts before enabling memory writes. Missing or unrecognized kinds fail
closed. Roll back by disabling memory and restoring the document-only
alias. Never route an old unfiltered reader to a mixed index. A dedicated
`MemoryHit` returns opaque candidates only. Hydrate under current RLS,
holder, source and consent checks. The document hydrator and evidence
allocator cannot accept a memory hit, even on an ID collision. Do not expose
memory snippets through document search, suggestions, statistics or facets.

### Audience changes (7)

Personal memory ships first. All scope changes stay disabled until durable
approval, deletion propagation and read-time revalidation exist. Every
transition requires a request by a currently authorized source curator,
current destination authorization and a separate recorded human decision.
Deny all unlisted transitions, cross-tenant changes and direct transfers
between users. A view at a narrower scope confers no right to copy.

| Source → destination | Requester | Required destination decision |
| --- | --- | --- |
| Personal → assistant | Personal owner | Assistant owner with current edit rights |
| Personal → organization | Personal owner | Tenant administrator |
| Assistant → organization | Current assistant owner | Tenant administrator |

Require affirmative consent from **each** source author for every
audience expansion involving private utterances, even if an administrator
requests it. Show the exact proposed text, provenance, destination and
audience. A source author may also be the requester. A requester cannot
approve their own request. Deny when a required separate decider is
unavailable. Require proof of audience access to document roots. Consent
cannot confer a document grant. Invalidate on audience or permission drift.

Bind the decision to a canonical hash of tenant, requester, source and
destination scopes and IDs, audience revision, exact payload, purpose,
all sorted typed provenance IDs and revisions, consent record IDs and
generations, nonce and expiry. Bind author consents to the same proposal
before incorporating their records in the decision hash. Recheck roles,
proofs, hash and expiry in the transaction that consumes the decision
once. Record an immutable outcome. Changes require a fresh request.
Retracted consent, deleted provenance or lost source access withholds
derivatives immediately on every read, including shared displays.

### Rolling summaries (2)

Keep the originals under existing retention policy. Generate asynchronously
outside the first-token path. Bind a summary to a tenant, owner, session,
covered message IDs and revisions, prior summary generation and cursor.
Commit with compare-and-swap. A retry cannot skip or duplicate turns.
Keep a separate context digest for exact request accounting.

Store an ordered structure of typed items with source references. Use
application templates for nonfactual controls such as pending requests,
completed operations and display choices. Never label free prose as a safe
control. A user's stated goal can be shown as attributed input by reading
the current original. It cannot establish an external fact. Treat any
source-derived claim as a reference to immutable evidence plus the complete
dependency set. Preserve inherited roots through repeated compactions.
Exclude hidden reasoning, provider control text, credentials, raw private
tool outputs and memory-derived facts. Do not import legacy unbound prose
into the new representation.

Materialize only after revalidating the source turn, effective assistant and
run scope and every root through the source owner below. Apply this at
assembly, display, jump, recall, sharing and reload. If any input to an
item becomes invalid, omit the whole item and schedule regeneration. If
dependencies cannot be separated, withhold the full summary. Never restore
it from a cached rendering. When a summary is stale, use the authorized
recent turns that fit or give a bounded context refusal. Show coverage
and permit jumping only to still-readable originals.

### Evidence and execution ownership (3–5, 12)

Before fan-out, commit an owner- and tenant-bound `answer_executions` row
with a unique attempt identity, stream, session, effective scope, deadline
and nullable final message link. Workers reference this committed execution
and a preassigned ordinal. Use short, independent RLS transactions for
worker lifecycle rows under the shared permits from ADR-0039. The serialized
coordinator alone records ordered tool results and their audit/trace
outcomes, keyed by execution and invocation. No concurrent sharing of
sessions or duplicate writes by workers. Keep lifecycle and tool events
distinct. Require the same owner, tenant, execution and session when
linking a committed message. A failed answer can settle without a message.
Recover interrupted executions with idempotent terminal transitions and
preserve admitted costs, denials and previously committed audit records.

A worker returns bounded typed claims with references and coverage. Reject
free-form summaries, out-of-lane references and fabricated handles. Each
reference must have been issued for the same execution and worker. The
lead rehydrates and checks the current principal, narrowed scope, exact
revision, visibility and permitted use for every reference.

| Evidence kind | Verification owner | Required identity |
| --- | --- | --- |
| Internal passage | Retrieval | Document, version, passage and quoted span |
| Public web | Governed web service | Approved snapshot, fetch identity, digest and span under current domain policy |
| Analytical cell | Governed dataset service | Immutable dataset revision, row, field and authorized lineage roots |

Unknown kinds and unsupported owners are denied. Do not refetch arbitrary
worker URLs. Require exact span support for extracts and reproducible
typed operations on verified values for derived numbers. Drop unsupported
claims, including fluent paraphrases that cannot be verified. Never accept
the worker's own verdict as proof. Pass only verified records and trusted
passages to synthesis. Only the lead mints canonical handles. Recheck at
publication and on read. Retain the immutable union of every permitted
source actually touched by the lead or any worker, including compacted
context, discarded claims and omitted citations. Persist that protected
lineage on the execution and propagate it to the message. Use
`messages.source_document_ids` for document roots and protected typed
provenance for other roots. Check the full lineage at reload and recall.
Track dependencies used for retained claims separately from both the
touched set and the displayed citations. A forbidden lookup contributes
no source ID to any of these sets. Follow ADR-0040 for sensitive replay
suppression.

### Admission and routing (6, 8–10, 14)

Admission precedes **each** completion, continuation, fallback, retry,
compression and worker attempt. The gateway resolves an opaque route ID
to its current tokenizer, window, pricing and cache behavior. Keep provider
categories inside `llm/`. Require an explicit verified positive input
window for unknown routes at registration and invocation. Reject unresolved
legacy routes before dispatch. A generic configurable fallback cannot
authorize a call. Count the entire serialized request including tools,
wrappers, multimedia and history. Retain output headroom and the safety
margin. Refuse when no conservative bound is available.

Use one atomic ledger per answer across all workers and retries. Reserve
full input, maximum output, calls, external operations and bounded cost
against current limits before dispatch. Protect final synthesis capacity.
Apply the common monotonic deadline. An independent background job has
its own admitted budget and tenant ceilings. A fallback must be repriced
and recounted. An active cost ceiling refuses unpriced work. Settle each
reservation once. Hold conservative debits for uncertain usage until
reconciliation. Cancellation cannot reset usage. Keep the tighter limits
from ADR-0039.

A cached tool definition grants no authority. Immediately before **each**
outbound MCP attempt reload tenant, principal, server ownership, enabled
state, grant, tool identity and schema revision, current policy, approval
binding and effective scope. Reject drift or unavailable checks, including
on retry. Do not silently substitute a rediscovered tool. Emit a content-free
denial and make zero outbound calls. Retain existing per-user cache
partitioning and invalidate on incompatible route or policy changes.

### Narration and retries (11)

Reuse the frozen [WebSocket schema](../../contracts/websocket-envelopes.schema.json)
and `ChatNarration` payload with visible `text` and a one-based `turn`.
Exclude reasoning and control fragments. For buffered output retain
unclassified text until the first tool-call fragment or tool-free completion.
A tool fragment classifies preceding visible text as transient narration.
Flush in order and close the transparent retry window on first publication
or tool dispatch, whichever comes first. Never persist narration as answer
text. A tool-free completion still requires the answer gates.

For existing speculative clients, a visible delta already closes retry.
When a tool fragment follows, retract the single outstanding answer block
once before emitting its visible narration. Preserve event order through
coalescing. A retraction cannot undo a disclosure. Keep protected content
buffered through validation and withhold it on cancellation or failed
validation. Emit no narration after a terminal.

Ordinary chat applies the [inline evidence gate](../specs/0025-inline-evidence-handles.md)
before publishing answer text. The existing narration envelope carries
server-authored progress during tool calls, since a tool fragment cannot prove
that preceding model text is safe to show.

## Consequences and verification

Keep new decisions Proposed through review and mark Accepted in the final
pre-merge commit (15). Amend accepted decisions in new records. This record
does not authorize promotion, new providers or worker dispatch.
Implementation gates include the following negative cases.

| Work | Evidence required before release |
| --- | --- |
| #1005 | Mixed-index collisions, old aliases, stale consent jobs, temporary mode, personal facts absent from synthesis, mutated promotion and revoked authors |
| #999 | Deleted or edited sources after two compactions, concurrent regeneration, partial visibility, multilingual long threads, bounded latency and inspector parity |
| #1062 and #1074 | Simultaneous retries at budget limits, parent rollback, duplicate delivery, mismatched evidence, worker cancellation and revoked roots even for discarded worker claims |
| Chat and gateway | Unknown small-window model, changed MCP policy after discovery, first-tool fragment split across chunks, retry after visible output, refusal before protected streaming |

Measure time to first visible feedback, verified answer latency, input and
output tokens, cost, dropped claims, stale recall and cache reuse at matched
answer quality. Preserve separate measures for attempted and unrun cases.
