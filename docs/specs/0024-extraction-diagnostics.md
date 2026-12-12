# Spec 0024 — Permissioned administrator extraction inspection

Tracking: [#628](https://github.com/k-sandhu/lumen-copilot/issues/628), depends on #621.

Record diagnostics beside exact extraction text/maps, including empty text:
character count, replacement characters, suspicious controls excluding ordinary
tab/newline/carriage return, native source-part kind/count, parts with text and
one-based blank part numbers. A blank native part is not diagnosed as a scan.
Count Unicode category `Cc`, including C0, DEL and C1, with only the stated
whitespace exceptions. Nonzero replacement/control counts are inspection
warnings, not a quality gate.

Probe DOCX/PPTX native tables and XLSX sheet grids behind lazy parser helpers.
The parser collects the probe's native cell inventory during its own package
load, so ingestion parses each OOXML package once; the probe reloads the bytes
only when no inventory is supplied (#873). Both paths measure identical values.
Resolve the DOCX main part and actual presentation slides through package
relationships, including legally renamed parts; ignore unreferenced slide parts.
Traverse DOCX row/cell content-control wrappers. Each nested table owns its own
cells and text, so a parent cell never absorbs its nested table's paragraphs.
Record probe type, table/sheet-region count, nonempty cell count and count of
cell strings absent from the rendered text after whitespace normalization.
Formula strings without a cached value count as source content for this probe.
This is a conservative text-presence heuristic: it cannot establish correct
row/column association, geometry or visual completeness. A matching string
elsewhere can mask a missing cell. PDF table coverage and unsupported probes are
explicitly unknown, never zero missing cells as a claim of completeness.

`extraction_diagnostics` is an optional nullable Document wire field. The service
first enforces existing document visibility, then projects diagnostics only for
principals with the administrator role. A role is not a visibility override:
another tenant or unauthorized document still returns 404. Members receive null
diagnostics. Preserve the existing committed document-view/list audit behavior.
Administrator diagnostic reads emit `document.viewed` events committed before
the response. The document inspector renders counts, blank parts and qualified warnings only
when the permissioned API supplies them, with no raw native cell text in metadata.

Compute diagnostics after native extraction and persist before chunk/embedding
work so extraction inspection survives later model/index failure. These describe
the latest extraction attempt, not activation of new chunks. Retained source text,
source map and replacement chunks still change atomically after embeddings, so
failed attempts do not retarget existing exact citation slices. A new attempt
replaces prior diagnostics; permanent parse failure records no invented coverage.
Both diagnostics updates and source/map activation merge their JSON keys in an
atomic tenant-scoped database update against current stored metadata. Overlapping
writers and cached ORM rows cannot restore an older map or erase unrelated keys.
Malformed bytes remain typed parse errors. No OCR, automatic retry/profile choice
or new quality gate. No additional dependency or migration beyond #621.

Acceptance: synthetic PDF blank page, decoded replacement/control text, omitted
native DOCX/PPTX table cells and sparse workbook retain measured diagnostics;
empty and ordinary text are distinguished; corrupt bytes raise typed errors;
tenant/permission/member negatives hide diagnostics; administrators can inspect
stored values after ingestion read-back, including a later embedding fault.
Event-handshaked interleaved sessions cover both write directions, current maps,
unrelated metadata, explicit null diagnostics and foreign-tenant writes. Renamed
DOCX/PPTX parts pass ingestion read-back; row/cell controls, nested ownership and
C1 controls have synthetic regressions.

Legacy diagnostics remain unknown until original bytes are re-ingested. Search
reindex does not reparse. Existing chunks and historical citation offsets are
never rewritten by inspection. Future structured parser evaluation must compare
these heuristic diagnostics with labeled content coverage rather than using
absence of warnings as an accuracy score.

## Collection ingestion diagnostics (#964)

An authenticated administrator may inspect an owned collection. Enforce the
same tenant, owner and document read checks as collection and document GETs
before counting, timing or ranking. Return 401 without identity, 403 for a
non-admin, 404 for absent or invisible collections and 422 for invalid filters.
Audit successful reads as `collection.ingestion_diagnostics_viewed` with the
collection ID only. Record access denials through the standard guards.

Filter the current snapshot by exact MIME type and creation interval [since,
until). Count waiting (pending and processing), processed (ready), failed and
cancelled separately. Retry count uses claims after the first, including
explicit reprocessing. The document ID and attempt number identify a generation.
Report nearest-rank p50, p95 and max milliseconds with sample counts for
completed or failed documents and each measured stage. End-to-end latency
includes queue and retry time from creation to terminal update. Freeze this
duration on new terminal writes. Legacy updated_at is an estimate and can
include later edits. Ignore missing, inverted and unmeasurable durations.

Keep only the latest attempt's measurements in existing ingestion metadata
under the terminal write fence. No checkpoint history or cancellation controls
are introduced here (#669). Group failures by allowlisted stage and category.
Rank timed files and failures independently by descending latency, UUID ascending
on ties and untimed failures last. Never return source content, raw errors,
metadata or credentials. Verify with a timed retry, cancellation, unknown and
missing samples, hidden mirrored files, bounded lists and durable audit read-back.
