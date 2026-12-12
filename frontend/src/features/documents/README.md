# Spaces — document organization, upload and viewer (`features/documents`)

The frontend documents slice (issues #49 and #571), built against the **frozen**
document/media contract and honoring specs 0004 (security & domain invariants), 0008 (media), and 0016
(native extraction outcomes). It builds in parallel with the backend (ADR-0006):
conform to the contract, mock the responses in dev and tests.

This slice STACKS on the #48 auth foundation — it reuses the `api/` client (bearer +
silent refresh), the auth `RouteGuard`, the app chrome, and the shared UI primitives;
it re-scaffolds none of them.

Choose **Spaces** to find document groups, select a space to upload into, or open **All documents** to browse your permitted files. The entry opens `/documents`. See [spec 0035](../../../../docs/specs/0035-spaces-and-folders-terminology.md) for the naming decision.

## Where the pieces live

Transport (the `api/` boundary — the only backend caller):

- [`api/documents.ts`](../../api/documents.ts) — typed `listCollections` /
  `createCollection` / `updateCollection` / `deleteCollection`, `listDocuments` /
  `getDocument` / `deleteDocument`, signed preview/download capability creation,
  paginated transcript reads, and extracted text.
- [`api/documentUploads.ts`](../../api/documentUploads.ts) — the `/api/v2` metadata-only
  multipart control plane plus direct storage PUTs. The shared manager bounds three
  files and four parts per file, uploads `File.slice()` bodies with no bearer/cookies,
  aggregates progress, retries/re-signs with jitter, resumes verified completed
  parts, and aborts provider sessions when cancelled before the non-cancellable
  completion boundary. An interrupted completion is reconciled idempotently.

Feature (`features/documents`):

- `model/queries.ts` — TanStack Query hooks for collections and documents.
  `useDocuments` **polls** (2.5 s) while any document is still ingesting
  (pending|processing) and goes quiet once everything is settled — so the
  pending→processing→ready→failed transitions surface without hammering the backend.
  Mutations invalidate the relevant keys.
- `model/uploadStore.ts` — ephemeral, client-side per-file upload state (Zustand):
  queued/preparing/uploading/finalizing progress + transient inline errors. It keeps
  the selected `File` only in memory so an error can resume in-session. The durable record is the `Document`
  (server state), which is NOT mirrored here (frontend/AGENTS.md).
- `model/useUploadDocuments.ts` — bridges the shared multipart manager to the store;
  maps typed failures, cancellation, fresh restart, and resumable retry.
- `model/presentation.ts` — pure lifecycle and extraction-outcome→tone/label/detail and byte-formatting helpers,
  plus the #89 trust-signal derivation: `ingestSteps` (the parse → chunk → embed →
  ready pipeline projected from `status` + `chunk_count`), `statusDotTone`, and
  `fileKind`. The #119 table polish adds `fileKindTone` (type-badge family),
  `relativeTime`/`documentFreshness` (the Updated column, from `updated_at`),
  `documentStatusPresentation` is shared by the list and viewer: pending/processing
  takes precedence over an older outcome, and settled documents distinguish no
  native text, unsupported format, ingestion failure, partial PDF text, and ready
  documents with indexed text. Its `searchable` value requires a ready lifecycle
  and positive chunk count, excludes empty/failed/unsupported outcomes, and honors
  an explicit false wire value. Legacy documents retain their status label unless
  a ready record has zero chunks; it reads “No indexed text” while its extraction
  outcome and processing stages remain unknown. Partial PDF
  text is described as incomplete native coverage because blank pages may be
  intentional. `ownerLabel` ("You" vs. an honest short id — there is NO display-name
  field on the wire), and `visibility` (the Visibility column, derived from the **real** INV-2
  owner-only invariant — the MVP backend carries no Confidential/Team/Org taxonomy,
  so we never fabricate one). No I/O — unit-tested directly.
- `components/CollectionsSidebar.tsx` — list / create / rename / delete (AC-1), under
  an **All documents** entry (#383). All documents is the default landing scope
  (`selectedId === undefined`) — the page never auto-picks the first collection. A
  selected collection that disappears (deleted) falls back to All documents.
- `components/DocumentUpload.tsx` — document/audio/video drag-drop + picker, bounded
  queues, aggregate progress, phase labels, pre-finalization cancel,
  resume/start-again, and typed
  per-file outcomes.
- `components/DocumentList.tsx` — all-documents or per-collection **table** to the documents.html
  wireframe (#119): columns Name + file-type badge, Space, Visibility (kit
  `PermissionPill`), Owner, Updated (kit `FreshnessPill`), Status — every column
  backed by a real document field. Filters by status / filename `q`, opens the
  viewer on a (ready) row click or keyboard, deletes; a `failed` row shows its error
  inline (AC-3 / AC-4). A non-ready row is not openable (no bytes to preview yet).
  The row is a `role="button"`, so the Delete action stops **both** click and
  keyboard (Enter/Space) propagation — activating Delete never also opens the viewer.
  With no `collectionId` it is the **All documents** scope (#383): one unscoped
  `GET /documents` page, owner/permission-filtered server-side exactly like a
  collection-scoped page (INV-1/INV-2), with each row's Space column resolved
  from `collectionNames`. The panel's scope heading (`h2`) and the table caption read
  "All documents" or the collection name. Pagination is unchanged — the first page
  only, as for a collection (load-more is #274). Uploads still need a chosen
  collection; in the All scope the upload zone asks for one but keeps every
  in-flight upload visible.
- `components/DocumentViewer.tsx` — a right-side **drawer** (#89 re-skin) that
  surfaces the metadata grid, the parse → chunk → embed → ready **ingestion trace**
  (kit `StatusDot`), and — when opened on a citation — the cited passage (kit
  `SourceInspector`), then uses the shared signed-access viewer: PDFs render in an
  unsandboxed iframe; audio/video use native `preload="metadata"` players above a
  paginated diarized transcript; office and text/markdown use extracted text. Media
  timestamps seek after metadata without autoplay, and an expired playback URL is
  refreshed once while preserving time/play state. A
  non-ready document explains it has no preview yet and skips the content fetch.
  Its status label and extraction explanation use the same presentation helper as
  the document list.
- `components/DocumentsPanel.tsx` — the feature root; the `/documents` route
  ([`routes/DocumentsRoute.tsx`](../../routes/DocumentsRoute.tsx)) wraps it in the
  auth guard + app chrome, reachable from the chat shell's Pages overlay.

## Invariants honored (spec 0004)

- **INV-1 Tenancy / INV-2 Permission:** a cross-tenant or not-permitted collection /
  document returns **404** (never 403); the UI surfaces it as "no longer available"
  rather than disclosing existence. Covered in `documents.test.ts` and the component
  tests.
- **INV-8 Input/state:** a malformed create body → **422** surfaces as an inline
  error; over-size → **413** and unsupported type → **415** surface as clear per-file
  upload errors (AC-4).
- **INV-4 Authn:** control-plane calls ride bearer + silent refresh. Signed storage
  PUT/GET requests deliberately carry neither Lumen authorization nor cookies.

## Out of scope (#49)

Sharing UI, connectors, and in-document highlight of cited passages — the last lands
with the chat citations UI, not here.

## Wiring up with the live BE

Contract-true against focused tests. Live integration must confirm multipart CORS
exposes ETag without credentials, completion returns one pending `Document`, subsequent reads project extraction
outcome and searchability, signed
media GETs support byte ranges, and transcript cursors/timestamps stay player-relative.

## Extraction inspection

Spec [0024](../../../../docs/specs/0024-extraction-diagnostics.md) adds administrator
inspection in the document drawer. Render only diagnostics supplied by the
permissioned API; frontend roles never grant document visibility. Counts describe
the latest extraction attempt and may outlive a subsequent embedding failure.
Blank parts are not classified as scans. Unknown table coverage stays unknown;
native cell text presence does not prove row/column fidelity or visual completeness.

## Filename request timing (#530)

`DocumentList` keeps the filename input immediate and passes the value settled by
`model/useFilenameFilter.ts` to `useDocuments`. Typing settles after 250 ms; the
wire still receives the same trimmed filename substring, collection and status.
Clearing (including whitespace) applies immediately. A status or collection change
applies the current input immediately in the new scope and cancels pending typing;
unmount cancels the timer. The hook never stores server rows. `useDocuments` keeps
its previous-row placeholders, cancellation signal, query keys and 2.5 s ingestion
polling unchanged. Empty copy follows the applied filter rather than pending text.

Deterministic fake-timer measurement: typing `handbook` at 20 ms per character
previously sent **8 filename requests** (`h` through `handbook`); with the debounce
it sends **0 during typing + 1 settled request** for `handbook` (87.5% fewer), in
addition to the initial unfiltered request. The regression suite covers clear,
status, collection, unmount and ingestion polling; the browser regression
`tests/e2e/document-filename-debounce.spec.ts` verifies the same typing and scope
behavior with intercepted contract-shaped APIs.

## Navigate Spaces on narrow screens (#776)

Below the `md` breakpoint (768 CSS pixels), the Spaces sidebar is a
labelled disclosure above the full-width document workspace. Choose space
shows the selected name and exposes `aria-expanded` / `aria-controls`. The panel
is independently scrollable and bounded to 256px / half the feature height.
Selecting a space or pressing Escape closes it and restores focus to the
trigger. Upload and document filters keep the same collection selection and query
behavior, including the 250ms filename debounce. At desktop widths the 288px
sidebar remains visible beside the independently scrolling document workspace.

Long filenames truncate inside a bounded name cell, retaining their full title
and accessible row label; horizontal table scrolling keeps all metadata/actions
reachable without widening the main pane. Empty guidance refers to Spaces
rather than assuming a sidebar on the left. No API or shell behavior changes.

Browser regression `tests/e2e/mobile-documents.spec.ts` measures 354/390px mobile
and 1440px desktop views, keyboard selection/focus, upload-picker access, debounce,
status filtering and loading/error/empty/long-name states. Before the fix, the
mobile main widths were 66px and 102px; afterward they are 354px and 390px, with
no page overflow. Desktop retains a 904px main beside a 288px Spaces pane
in the 1192px shell content region. Screenshots are written to `output/playwright`.
