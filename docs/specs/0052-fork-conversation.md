# Spec 0052 — Fork a completed answer

[Issue #1012](https://github.com/k-sandhu/lumen-copilot/issues/1012) covers
the first slice of #533. Follow [spec 0004](0004-security-and-domain-invariants.md),
[ADR-0011](../architecture/0011-assistant-and-agent-runtime.md)
and [ADR-0042](../architecture/0042-evidence-and-memory-boundaries.md).

## Interaction and contract

A persisted, completed assistant answer offers **Fork from here**. The
keyboard-accessible action names the selected answer. Explain that the
current chat stays intact and the new chat gets a separate history through
that answer. Confirm once before creating. Keep focus predictable on cancel
and failure. Prevent repeated activation while pending. Show a retryable
error for network failures, a non-disclosing unavailable message for 404,
and an actionable boundary or eligibility message for 409. Never submit a
model request or resume a tool as a side effect.

POST /chat/sessions/{sessionId}/messages/{messageId}/fork takes no body.
Return 201 with the standard ChatSession and a fork_origin object carrying
session_id and message_id. GET of one session includes the same optional
object when its origin still exists and is visible to the caller. Lists
can omit it. Open the new chat through the normal session route. The origin
link jumps to the exact target answer in the original chat, loading more
history when needed. Provide a return path via browser history. Highlight
and focus the destination once. A missing origin must not open a different
answer. Use the existing responsive workspace, support keyboard-only use,
screen readers and reduced motion.

## Permissions and lifecycle

Require the current authenticated tenant and exact owner for both the
session and message pair. Return 401 without authentication, 404 for unknown
or foreign identity, 422 for malformed identifiers, and 409 for a cancelled,
incomplete, or unsafe prefix. A persisted assistant message with a final
answer or a completed clarification is a valid boundary. Never import pending
or cancelled work. Refuse if the saved model or pinned assistant can no longer
be resolved. Preserve the exact assistant version, restrictions and model.
A fork is private, belongs to the caller and has a generic title independent
of all source content and any later title changes.

Take a stable prefix ordered by (created_at, id) through the selected
message. Copy only plain conversation rows, needed citations and their
evidence identifiers. Verify current access to every document in immutable
answer provenance and citation joins before copying. Unknown provenance or
an inaccessible source fails closed. No content in error messages or audit
metadata. Recheck current document permissions on branch reads and use.
Preserve citation identity within the child without aliasing later handles.
Keep a separate child session and message IDs. New answers, summaries,
spend, approvals, outstanding questions, artifacts, tool invocations,
subscriptions and execution state belong to their own conversation.
Do not copy or run any parent side effects. Do not copy a summary or cursor.
A later turn in either chat never changes the other. Deleting the original
removes the live origin link while preserving the independent authorized copy.
Permission loss to evidence hides affected content and prevents reuse.

## Persistence and verification

Use a transaction with bounded pages, independent identities, deterministic
ordering, counts-only auditing and atomic rollback. Compare a reference
snapshot and bounded reconstruction at several depths, including the first
follow-up. Validate independent continuation, simultaneous branches, deletion,
membership changes and owner/tenant boundaries with synthetic fixtures. Use
disposable PostgreSQL for migration, authenticated round-trip and cleanup.
The branch adds no new provider, model charge or new external permission.
