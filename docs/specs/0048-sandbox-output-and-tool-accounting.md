# Spec 0048 — Durable sandbox output and tool accounting

[Issue #577](https://github.com/k-sandhu/lumen-copilot/issues/577) uses the
governed artifact store and tool context from
[#576](https://github.com/k-sandhu/lumen-copilot/issues/576). The sandbox
runner and approval policies remain those of [ADR-0020](../architecture/0020-reusable-root-sandbox-sessions.md)
and [ADR-0036](../architecture/0036-hardened-sandbox-profile.md). See
[spec 0004](0004-security-and-domain-invariants.md) for ownership and audit
obligations. Binary transport and hardened read-only mounts are separate
[#1060](https://github.com/k-sandhu/lumen-copilot/issues/1060) work.

## Origin and visibility

The authenticated principal owns the Python run and its captured files.
`CodeRun.id`, `Artifact.id`, the parent background `run_id`, and the
`tool_invocation_id` identify distinct resources. Bind the chat session,
assistant message, parent run if present, and the governed tool invocation
allocated before dispatch, using trusted runtime context. The artifact
back-link `code_run_id` identifies the code execution. A code run exposes
the assistant message and invocation when known. An assistant message's
persisted `run_python` invocation links its exact code run only when the
caller can see both, the message/session/owner/tenant match, and the
association is unambiguous. Do not derive links from model language, UUID
shape, names, coincident ordinals or untrusted runner metadata. The artifact
route authorizes only an artifact ID. The code-run route authorizes only a
code-run ID. A UUID of the other kind is never an alias.

The chat-side run commits in its dedicated transaction so existing Stop and
runner ownership can observe it. Message and tool invocation provenance can
be assigned before the answer transaction writes those records. A subsequently
cancelled or failed answer can leave a committed run and its artifact in the
owner's session/global inventory. Only a committed, matching invocation can
hydrate a code-run link in message history. No transaction may create a
successful artifact link pointing to an uncommitted object record.

Migration 0061 adds typed provenance and optional capture status while
preserving ID values and visibility. Backfill legacy artifact origins only
when the existing output membership, the legacy `Artifact.run_id` value
and tenant, owner and session all agree. The typed origin then replaces
that overloaded selector while any actual parent run keeps its own field.
Opaque or contradictory legacy references cannot establish a relation on
read. Keep existing content bytes and artifact IDs. The reversible downgrade
restores the old linkage representation for verified sandbox artifacts
before dropping the new metadata columns. It leaves older ambiguous rows
untouched and preserves bytes, members, chat records, run IDs and ACLs.

## Capture and completion

Capture only completed regular files under the execution's designated
output directory. Reject symlinks and hard links, absolute/traversing or
ambiguous path names, name collisions in the flat artifact namespace,
malformed manifest records, over-limit members and files disallowed by
the artifact MIME allowlist. Keep the existing runner's 64-file ceiling,
bounded archive reader and effective output-byte cap. Reapply the count,
size, name, uniqueness and allowed-type checks to the artifact manifest
before storing any affected member. Do not silently cut a file to fit.
Log safe structural rejection metadata without filename or payload.
Use the existing active-content handling on download.

Use the artifact service, a unique key per planned upload, an independent
savepoint for each upload's row and audit, and commit the accepted outputs
together with the terminal code row and its finish audit. Artifact audit
identifies the code run, invocation, assistant message, session and parent
run when known. A failed member keeps its row and audit out of the commit.
After the execution transaction closes, read back uncertain commit
outcomes by tenant and delete only unreferenced reserved keys. This covers
an upload or transaction whose acknowledgement is lost. If the database
cannot confirm an outcome, leave the bytes for reconciliation
([#819](https://github.com/k-sandhu/lumen-copilot/issues/819)). Never remove
an object used by a committed artifact or duplicate an artifact/audit when
retrying a terminal code run. On cancellation use the existing confirmed
cleanup and admission fences. No code-result success may precede commit.

Report output capture separately from Python process status.

| Capture status | Meaning |
| --- | --- |
| `complete` | The complete admissible manifest was captured. An empty list confirms no output files were produced. |
| `partial` | Some validated files are durable, and at least one candidate was omitted, rejected or failed to persist. |
| `failed` | Capture was attempted and files may have been lost or rejected. No files are confirmed durable. |
| `not_attempted` | Execution never reached output collection. |
| Field absent | Legacy result or older runner with unknown capture completeness. |

A successful process with partial/failed capture has a failed tool result
with the stable `code_output_capture_incomplete` error and carries the
already committed artifact IDs for any successful members. Failed Python
can retain already completed, verified artifacts for inspection, and its
tool result still reports the process failure. Empty stdout-only success
with a verified complete scan tells the model and UI no files were
produced. Unknown legacy output stays unknown. Do not present the
code-run UUID as an artifact or offer it to the model as a downloadable
reference. Generate file controls only from the trusted artifact ID list.

## Client and accounting

Keep the existing REST and WebSocket routes and legacy typed ID fields.
The optional `output_capture_status` (REST) or `outputCaptureStatus` (WS)
carries the status above. A `code_result` is still a code-run settlement
within the chat transport and appears after durable terminal state. Reuse
`artifact_ids` and `artifactIds` for committed artifact identifiers. Reload
uses the persisted invocation-to-code-run relation and the authorized
code-run GET. The match requires trusted linkage, with no fallback to
provider tool payloads, legacy prose, or UUID discovery in answer text.
Handle pending/unknown, empty, partial and failed states explicitly.
Invalidate both session and global artifact lists after a code result with
committed outputs, with final-answer invalidation as a recovery path.
Artifact deep links resolve the exact requested file through the owned
detail endpoint even if the file is outside the first list page. Unknown
or foreign IDs show the unavailable state.

Return session-wide `tool_counts` in the existing authenticated session
usage endpoint. Group persisted `tool_invocations` by tool within the
authorized tenant and session and count each distinct durable invocation
once, including denials and errors. Count failed invocations by `ok=false`.
Do not use message-page size, unique tool names, provider call IDs or
sandbox execution/audit counts as proxies. The new server returns an
empty array when there are no records. An older response omits the
field, in which case the client can show a clearly labelled loaded-history
count. Full-session counts never require paging through all messages.

## Verification

- In one governed answer, run Python twice, first stdout-only and then
  producing a file. Verify two persisted invocation IDs, exact originating
  run and message joins, one code/artifact audit per occurrence, no-file
  vs file outcomes, and correct tool counts with paginated history.
- Reopen the answer and open the exact file from chat and global Artifacts.
  Read back exact bytes and checksum. Code-run, invalid and foreign IDs
  remain opaque across APIs and controls.
- Exercise unsupported files, duplication, malformed archive entries,
  truncation, storage failure before/after upload, audit failure,
  commit failure before/after acknowledgement and confirmed cancellation.
  Verify capture state, audit count, storage and row counts, and no late
  successful terminal. Validate migration with authenticated tenant/owner
  positives and negatives and upgrade/downgrade round-trip.
- Run a synthetic sandbox and object storage round-trip with read-back and
  delete the disposable state. Run offline runner, API, frontend and
  contract checks without a live model provider.
