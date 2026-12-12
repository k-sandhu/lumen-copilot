# ADR-0040 — Governed analytical datasets and lineage

**Status: Accepted · Effective on merge · 2026-12-11 · [#1053](https://github.com/k-sandhu/lumen-copilot/issues/1053)**

This decision connects governed SQL, Python computation, inline visuals and
multi-agent synthesis. It extends [ADR-0037](0037-governed-query-boundary.md)
and applies [spec 0004](../specs/0004-security-and-domain-invariants.md) to
retained analytical data. #1038 currently returns an execution receipt and
bounded pages. Those pages can observe different source states and are
insufficient to certify one retained snapshot. Existing documents, ordinary
artifacts and connector admission retain their current contracts.

## Identity and representation

| Reference | Identity and purpose |
|---|---|
| `QueryExecutionRef` | `{query_run_id}` identifies a performed read and its server receipt. A conversation can label it `Q#`. A draft, failed execution, or a receipt without a verified dataset cannot cite cells. |
| `DatasetRevisionRef` | `{dataset_id, revision_id}` pinpoints an immutable typed snapshot. Every value points to this revision. The dataset ID can group revisions for discovery but never resolves to a latest revision during a read or citation. |
| `CodeRunRef` | `{code_run_id}` identifies a real sandbox execution and its generation. Label it `R#` when shown in the conversation. A run may yield zero or more datasets and artifacts. |
| `ArtifactRevisionRef` | `{artifact_id, revision_id}` identifies one immutable output with its own format and ACL. Label it `A#`. A tabular artifact links to the dataset revision it exposes. Making a table view of a dataset reuses the dataset bytes. |
| `EvidenceRef` | A typed locator with a verified subject. A `dataset_cell` carries `dataset_ref`, zero-based absolute `row_index` and `field_id`. Document evidence keeps existing source/offset semantics. A query, code run or artifact ID alone cannot attest a value. |

All identifiers in the table except `row_index` and display handles are opaque
UUIDs. Fields get opaque UUIDs stable within the revision. Sorting, projection,
filtering and paging preserve each returned row's original ordinal and field
identities. Aggregation, reshaping and a new read produce new revision identities.
Human-readable handles belong to the conversation's reserved namespace. Extend
`EvidenceHandles` in #1058 with server-issued query and artifact entries and
preserve the established document/public-web rules. A handle persists only
opaque references and digests, never a copy of governed values. `R#` represents
code-run provenance and cannot be used as a cell citation or database handle.

## Storage, publication and retention

Reuse the existing repository and `ObjectStore` boundaries. Keep `query_runs`
and `dataset_revisions` tenant-bound with non-null tenant FKs, tenant-scoped
identity constraints and `ENABLE` plus `FORCE ROW LEVEL SECURITY`. The
production application role must be subject to these policies. Keep explicit
ownership/grants at the service gate. Public references never take a tenant,
owner, storage location, row-count claim or digest from caller input. Follow the
[PostgreSQL row-security rules](https://www.postgresql.org/docs/16/ddl-rowsecurity.html).

An execution record contains the source receipt, actor, producer and outcome,
execution time, normalized query and parameter fingerprints, retention, and
optionally encrypted logical query and typed parameters for an authorized
explicit refresh. A dataset revision records its producer, verified schema,
row and byte counts, immutable content digest, object key, absolute expiry,
provenance roots, and evidence tier. A linked artifact revision records the
dataset reference and the same flattened dependency envelope. Keep lineage
edges and production receipts for explanation and integrity checks. A read uses
its revision's flattened roots directly. This separates entities and production
activities in the sense described by the [W3C PROV data model](https://www.w3.org/TR/prov-dm/).

Store internal Parquet to support bounded column projection and small JSON
manifests under the existing tenant-prefixed `artifacts/` object namespace.
Use a versioned manifest with canonical field IDs, data types, nullability,
precision/scale, units, UTC timestamps with display timezone, chunk checksums
and row ordinals. Validate the written object against the manifest. Bound
writer and reader resources, including file metadata, decompression and page
scans. Preserve exact signed integers and decimals as strings on JSON display
wire. Use Parquet's typed annotations and explicitly verify precision and
UTC semantics against the [Parquet logical types](https://parquet.apache.org/docs/file-format/types/logicaltypes/).
The internal format leaves user upload and validation policy unchanged. Produce
CSV on demand from an authorized snapshot. Apply the application export
sanitizer before writing any spreadsheet-interpreted cells.

Use a 24-hour default maximum retention for new analytical snapshots, shortened
by tenant/source policy and the earliest contributing dataset expiry. Never
extend that expiry by reading, transforming or sharing the snapshot. An
explicit new source read creates its own expiry. At expiry or deletion, stop
serving the revision before asynchronous deletion of bytes. Preserve opaque
troubleshooting receipts according to audit retention. An unavailable or expired
object is withheld even if the parent metadata still exists.

Stage each immutable write using the durable intent and reconciliation model
from [#819](https://github.com/k-sandhu/lumen-copilot/issues/819). Reserve its
scoped identity, write and verify bounded bytes under that intent, then commit
the visible metadata, complete lineage, retained reference and audit outcome
atomically. Only a completed, verified revision is eligible to publish. After
crash, retry or ambiguous commit, reconcile by intent and committed references.
Delete bytes only when no matching committed or in-flight writer can reference
them. Never share a physical object across unrelated tenant or ACL boundaries.
Materialize from a single verified snapshot or an adapter-attested stable
snapshot cursor. #1038's current live continuation alone cannot prove that.

## Flattened roots and revocation

The trusted execution layer determines roots and joins their complete union
before publication. Inputs include directly read documents, exact DB source
and view scopes, every dataset or artifact staged into computation, and
anything used by synthesis. A document root pins the document ID and immutable
content revision or passage fingerprint. A DB root pins the view and policy
generation, the authorized row partition used by that execution, and required
column scope. Store a tenant-keyed digest of source-principal evidence where
needed. Access to the view alias alone does not authorize values read under
another row partition. Each reader must still be entitled to the snapshot's
actual row and column scope. A changed mapping, generation, unknown content
revision, unavailable ACL or ambiguous snapshot scope denies access.

Store sorted, deduplicated roots with each governed `dataset_revision` and
artifact revision in bounded `provenance_roots` metadata. Require every root to
resolve under the same tenant. Use a maximum of 64 root descriptors per revision
at initial rollout. A missing root set, invalid descriptor, incomplete union
or overflow withholds the result, including during materialization. Retain
server-verified DAG edges for explanation. Never fall back to recursive reads
or a truncated root list. A reusable sandbox generation accumulates the union
of **all** staged dependencies and inherits their earliest expiry and narrowest
uses. Update that union before execution. Every output from that generation
uses the union even if the latest code call declares only a subset. Revalidate
before reuse and before releasing output. On revocation, terminate the old
generation and require a fresh empty generation. Never copy its filesystem.
See [ADR-0020](0020-reusable-root-sandbox-sessions.md) and
[ADR-0036](0036-hardened-sandbox-profile.md).

One `AnalyticalAccessService` gate requires same tenant, current owner or
explicit scoped grant, verified unexpired revision, and present permission
for every root and the intended use. Resolve current group membership and
use the canonical document and source-policy checks. Match the bounded flattened
set against current authority in one set-based application decision. This gives
constant authorization depth and database round-trip count independent of the
lineage graph. Evaluating the roots still does work proportional to the bounded
set. Use authoritative policy epochs and source refresh qualification rather
than treating a cached prior allow as live entitlement. Under a stale or unknown
authority, release nothing. See [ADR-0022](0022-group-access-model.md).

Check at planning and materialization admission, hidden-resource resolution,
sandbox staging/reuse, final publication, reload, page projection, download and
recipient delivery. Bind the checked authorization generation to the operation.
Join final publication and permission confirmation in the same guarded commit,
or reject if a relevant epoch changed before handoff. Revalidate before sending
protected bytes; stop any ongoing pagination or delivery upon policy change.
Revocation cannot retrieve bytes the user has already received. On a known
revocation, clear any displayed or staged copy at the next access check and
stop reuse. An opaque 404 covers missing, stale, expired, foreign, unowned and
revoked revisions. Persist a content-free `permission.denied` event with safe
resource and outcome metadata. The protected operation fails closed if its
required audit writer is unavailable.

## Historical reads and evidence integrity

Opening an old answer, visual or artifact checks current authority for its
exact historical revision. If eligible, render that immutable snapshot with
its original source time and evidence tier. Expiry or revocation shows a generic
withheld placeholder rather than old labels, values, citations or prose that
would disclose them. An explicit refresh authorizes a new source read with a
new execution, revision and conversation handle. History is never rewritten.
An unavailable source or stale snapshot cannot trigger a background refresh.
The table interface in #1058 and inline visuals in #1055 pin the exact revision
even when an artifact name or saved target now points to a newer one.

- **Verbatim** marks an attested source read and exact cells or a deterministic
  server projection with verifiable row/field identities. Sorting and omitting
  rows or fields preserve original values and provenance. An operation that
  computes new numbers cannot advertise them as literal source cells. A valid
  source receipt carries the logical query context and observation time so
  readers can distinguish a query aggregate from a base-table observation.
- **Derived** marks model-authored Python, cross-agent synthesis or any
  transformation that produces new values. Record ordered input revisions and
  digests, the originating SQL/parameter receipt, code digest and verified
  immutable code reference where retained, runner image digest, dependency
  manifest, deterministic settings and the output digest. Reproduction requires
  the actual scoped instructions, inputs and environment. If any are unavailable,
  label the reproduction unavailable. Source citations substantiate inputs, and
  do not certify the model's calculation. Keep the tier attached through export
  and subsequent transformations.

Before streaming/publishing a claim or block, verify its exact evidence and
all roots after tool completion. A revoked or invalid sole reference withholds
the dependent claim, not just its marker. If the server cannot determine which
claim depends on rejected evidence, withhold the containing factual answer.
Preserve unrelated verified claims only where evidence independence is proven.
Coordinate the general answer publication gate with
[#1042](https://github.com/k-sandhu/lumen-copilot/issues/1042) and keep phases
consistent with [ADR-0024](0024-agent-tool-contract-v2.md).

## Allowed use and sensitive-turn handling

Every governed source declares approved uses. Intersect all contributing
sources, tenant restrictions, requester permissions and the exact operation.
Allow no use absent a positive effective grant. Holding a `DatasetRevisionRef`
never grants reuse. The newly governed downstream uses are checked in #1059.

| Use | Enforcement |
|---|---|
| `read` | Inspect the bounded authorized snapshot and indexed evidence. Recheck before delivering rows. |
| `model_context` | Pass only the minimal permitted projection to an approved model route. Re-evaluate across agent hops. Never transfer arbitrary source objects. |
| `sandbox_compute` | Stage verified content read-only into the approved isolated runner after recording its roots. Refuse egress or reuse if the source or generation is stale. |
| `local_visualization` | Render verified server projections in the app-owned visual grammar. Tier 2 arbitrary scripts receive no sensitive database data. |
| `persistent_artifact` | Store a derived output only with the completed manifest, bounded inherited retention and full lineage. Does not imply download. |
| `download` | Explicit CSV/export request, bounded authenticated delivery with current root checks. A reusable unaudited object URL cannot satisfy revocation. External delivery also requires its own approval and fresh independent recipient checks. |
| `web_search` | Prohibited for governed analytical inputs, derivatives and sensitive-turn context. No hidden MCP or other egress as an alternative. |

Mark the full turn sensitive at admission when its mode or attached handles
can consume governed analytical data, before any prompt, step or tool is
published. Propagate the classification to async tasks, sandbox staging,
subagents and synthesis. It is monotonic. If a later tool would introduce a
protected input into a turn that already started recording or streaming without
the guards, refuse that access or restart in a protected turn before reading.
No exported span contains questions, SQL, parameters, cells, raw model prose,
filenames, provider-selected identifiers, error payloads, or argument text
from the turn, even when global content capture is enabled. Drop affected
spans or record only trusted bounded structure. Keep safe aggregate metrics and
durable opaque audit evidence under [ADR-0027](0027-llm-observability-phoenix-and-metrics.md).

Only safe control events, validated specifications and opaque references go to
Redis replay or historical message content. Keep protected payloads out of
browser URL state, trace/log/error reporting, analytics, rolling summaries,
personal memory, prompt caches and speculative display. Deliver protected
values through a freshly authenticated bound projection. A live path without
such a check withholds values. Preserve no raw prose that re-encodes protected
cells outside that same evidence-gated delivery. Follow the same rule for
worker logs, fallback providers, manual debug capture and browser retries.

## Verification and delivery

| Negative fixture | Required result |
|---|---|
| Another tenant or owner for a valid dataset or artifact UUID | Opaque 404 and durable denial, no object lookup on that scope. |
| Parent database view revoked after computation, before publication | Discard staged response, claim and block. Denial audit only, even if the user owns the output. |
| Parent document revoked before old chat reload | Withheld placeholder. No old values, references or dependent claim text. No query rerun. |
| Database mapping changes to a different partition or narrower columns | Historical revision denied, even if the view is still discoverable. |
| Earlier sandbox input is revoked before next `run_python` | Destroy the tainted generation. No staging, reuse, or prior filesystem copy. |
| Root revoked after export preparation or before delivery | No bytes sent, URL issued or recipient payload published. |
| Missing roots, overflow, stale authority or incomplete telemetry guard | Fail closed through all consumers. No incomplete lineage can publish. |
| Client supplies digest, column identity or guessed cursor for a different revision | Reject the request (422 or opaque 404 by scope). No lookup by latest revision. |
| Worker death, interrupted upload, simultaneous writes, lost commit acknowledgement | Only a verified committed object/revision is visible. Reconciliation preserves any object with a committed or in-flight reference. |
| Unsupported factual claim after the only evidence marker is rejected | Withhold claim or containing answer. Preserve independent verified content. |
| Distinct synthetic secrets in question, SQL, rows, code and provider correlation | Zero matches across Phoenix, logs, Redis replay, summaries, memory, URLs, web search or MCP. Enable global content capture in the fixture. |
| Expired snapshot or unavailable live source on reload | Withheld. Explicit refresh alone can create a different receipt and revision. |

[#1058](https://github.com/k-sandhu/lumen-copilot/issues/1058) owns storage,
projection and handle plumbing. [#1059](https://github.com/k-sandhu/lumen-copilot/issues/1059)
owns the shared authorization and sensitivity boundary. Validate mixed database
and document roots with the [#1055](https://github.com/k-sandhu/lumen-copilot/issues/1055)
visual projection contract and with the sandbox and synthesis consumers before
enabling governed reuse. Do not enable deployment-wide external query execution
until the independent connector release gates in ADR-0037 are satisfied.
