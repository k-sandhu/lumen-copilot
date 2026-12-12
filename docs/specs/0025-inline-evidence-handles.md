# Conversation evidence and inline citation selection

Tracking: [#436](https://github.com/k-sandhu/lumen-copilot/issues/436).
Depends on [complete passages](0014-complete-search-passages.md) (#611).
Persistence migration: `0048_evidence_handles` follows `0047_ingestion_locations`.

Tools show conversation-scoped S (passage), D (document) and W (web evidence)
handles beside human-readable source names. IDs and offsets remain server-side.
Every use rechecks current permissions and answer scope. Corpus identity records
hold source IDs, spans and a content hash, not source text. Media timestamps,
segment and speaker provenance contribute an additional hash without storing
transcript or speaker plaintext. Changing media provenance changes the passage
identity, so the final permission read rejects the old handle.
Model-visible and compacted passage labels retain player time and speaker provenance.
The final SQL read preserves all media provenance fields so unchanged audio and
video evidence resolves to the original handle. Non-ready documents remain
excluded by the retrieval publication guard, including during revalidation.
Public web records hold validated URLs and the exact visible evidence. Handles
survive compaction
independently of the prompt, are never reassigned and die with the conversation.
Atomic reservations may leave numbering gaps after an aborted answer.
Reservations commit through the coordinator's session before any tool writes,
then restore the transaction-local tenant binding. Serial and denial-only paths
do not acquire a second database connection. Preview reservations remain inside
the preview's rollback boundary.
The reservation also precedes carry-forward rehydration audit writes, so a later
context rejection restores only uncommitted events and retains every completed
read and invocation without duplicate event identities (spec 0018).

The final model answer cites `[S1]` or `[W1]` inline. Only permitted, currently
visible cited evidence is persisted. D handles serve navigation. If any visible
citation marker is unknown, unavailable, noncanonical, or a navigation handle,
withhold the whole answer and deliver the existing zero-citation fallback
([#1042](https://github.com/k-sandhu/lumen-copilot/issues/1042)). A valid citation
elsewhere in the answer cannot establish the provenance of the rejected claim.
A generated refusal or ordinary conversation without source markers keeps its
original text. The marker check does not assess whether unmarked prose contains
factual claims. Clarifications contain no citations. A visible marker in the
question or its option text triggers the same fallback.
`get_document` resolves a D handle from the current owner/tenant conversation,
including persisted handles from earlier turns, then uses the same permissioned
retrieval read as a UUID input. A handle supplies identity, never a grant; missing
or foreign-conversation handles cannot resolve, and revoked documents remain hidden.
Selection and rejection apply only to citation text positions in CommonMark.
Literal code, raw HTML, and Markdown link/image labels and destinations retain
their original bytes, including marker-like text.
Compaction retains labeled visible evidence rather than merely its source ID.
Recalled conversation prose is navigation, never source evidence.
Generic tool content and its complete transitive document provenance remain
intact alongside labeled passage evidence.
If selected corpus evidence is revoked, changes, or leaves the answer scope
before final persistence, display and store the honest zero-citation fallback.
Hold all candidate answer text, including continuation, until final selection and
permission checks finish. Unchecked model text from a tool-calling turn also
stays off the wire. The progress stream uses server-authored status and the
existing structured tool events. After a rejection, only fallback text can
appear as answer deltas, in storage, or on reload. Publish no citations or
follow-up suggestions for a withheld answer. The final permission read emits a
count-only evidence-rehydration event. The answer audit records withholding
without rejected marker values, claims, or denied source identity.
Candidate-generation traces carry no model input or output content, including
the initial text passed to a length continuation. They still record usage and
timing. A turn can record the validated final output under the existing
telemetry policy.

Stop keeps the cancelled outcome. A cancelled candidate that did not complete
validation never appears as text. If validated text already reached the client
but the answer transaction has to roll back, retract it before the cancelled
terminal because its citations will not commit. A failed persistence or error
terminal also clears uncommitted answer deltas using the existing whole-turn
retraction event.
Multiple revisions of one chunk retain distinct handle candidates during the
answer. A cited current revision is persisted with its matching handle; citing
an old revision, or mixing old and current revisions, triggers the same complete
answer retraction. Chunk-level deduplication must not discard a later handle.

Corpus REST/WS citations add optional `handle`; legacy citations retain numbered
sources. The handle coexists with media timestamp, transcript-segment and speaker
fields through persistence, reload and WebSocket delivery. Redacted citations
retain only their nondisclosing shell, without media provenance. Chat and run-detail citations use that same shape and preserve the
handle on reload. Public web evidence is a separate additive REST `Message.web_citations`
array and `event:web_citation` payload, with no invented document or chunk IDs.
`done.citationCount` counts both types. Both event types arrive after final
resolution and before the terminal; streaming and reloaded handle links resolve
to the same persisted identity. Unknown events remain forward compatible.
Audited reads and refusals commit their transactions; route tests verify events
in an independent read-back transaction without manually committing the route.

Verification covers used-only citations, unknown handles, refusal zero citations,
revocation/tenant/conversation isolation, durable allocation gaps, compaction,
round-trip reload and safe accessible links. No phrase-matching refusal detector
is introduced; supported premise corrections may cite their supported claims.

The loopback HTTP and WebSocket fixture used synthetic model output and inserted
150 ms between the first candidate text and its final marker. Across three
valid samples, median send-to-progress was 34 ms, send-to-answer was 226 ms and
send-to-terminal was 245 ms. Across three rejected samples the medians were
28 ms, 210 ms and 223 ms, with the fallback as the only answer text. The fixture
read back each answer over REST, closed the server and disposed its in-memory
database. The gate adds the remaining generation and citation recheck time to
answer visibility. Progress stays available during that interval. These
measurements cover local scripted responses without provider or network latency.
