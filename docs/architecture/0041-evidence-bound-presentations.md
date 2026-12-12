# ADR-0041 — Evidence-bound presentations and isolated interactive views

- **Status** Accepted
- **Date** 2026-12-11
- **Issue** [#1055](https://github.com/k-sandhu/lumen-copilot/issues/1055)

## Context

[#533](https://github.com/k-sandhu/lumen-copilot/issues/533) needs grounded
visual answers in chat. [#1016](https://github.com/k-sandhu/lumen-copilot/issues/1016)
needs interactive deliverables with revisions. The existing sanitized Markdown
renderer and artifact preview serve passive content. Preserve the existing
download-only handling for rendered-active formats, including the HTML and SVG
formats discussed in [#435](https://github.com/k-sandhu/lumen-copilot/issues/435).
Apply [INV-2 and INV-3](../specs/0004-security-and-domain-invariants.md)
to every visible value and its source, including replay, export and sharing.
[#1053](https://github.com/k-sandhu/lumen-copilot/issues/1053) owns the data-use
policy and immutable lineage. This ADR supplies the presentation and browser
boundaries. The [JSON Schema draft](0041-presentation-schema-draft.json) is
for the contract freeze and does not change the live API or WebSocket.

## Decision

### 1. Tier 1 uses a closed presentation grammar

Expose one governed `present_data` tool for authorized published or
session-scoped dataset revisions. Read-only validation and in-turn staging
use T0. Persisting an owner-scoped presentation descriptor uses the existing
T1 artifact boundary, tenant tool policy and durable audit. Shipping any
share, publish or external delivery requires its own permission and approval
path. The tool cannot execute a query, promote access, or approve an action.
Enable the tool only when the dataset store and final permission check are
available. A failed or ambiguous check yields a refusal.

The tool takes `schema_version: 1`, `dataset_ref: {dataset_id, revision_id}`
and one `spec`. Both IDs are UUIDs. Field UUIDs are stable within the immutable
dataset revision; use the exact field ID from the verified schema. The
separate `artifact_ref: {artifact_id, revision_id}` addresses the presentation
revision. Display handles such as Q#, R# and A# never resolve as IDs.

| Kind | Fields | Validation and rendering |
| --- | --- | --- |
| `table` | Ordered `field_ids` | 1–12 distinct visible fields, page in immutable row order, up to 50 rows per response. |
| `chart` | `chart` is `bar` or `line`, one `x_field_id`, 1–4 distinct `y_field_ids` | At most 100 x-domain rows. Bar accepts categorical or temporal x. Line accepts strictly increasing temporal or numeric x in verified order. Reject duplicate x values, mixed y units, incompatible types, unsafe coordinate domains and overflow. Use source-aligned units, a zero baseline for bars and explicit null gaps. |
| `kpi_grid` | One zero-based absolute `row_index`, 1–6 distinct `field_ids` | Show exact values from one verified row with field labels and units. Null and missing are distinct. |

For every selected cell, resolve the lineage reference
`{kind: "dataset_cell", dataset_ref, row_index, field_id}` to the same
immutable revision and current permitted roots. Labels, units, precision,
types and display timezone come from verified metadata. The model cannot
supply values, arbitrary labels mixed into numeric series, formatter code,
URLs, raw visualization specifications, HTML, SVG, CSS, embedded data or
config for external loading. The renderer does no filtering that changes a
denominator, computed KPI, sampling, rounding of exact values, imputation
or aggregation. An already-computed authorized dataset revision can supply
aggregates with its own lineage and documented policy. Preserve the source
classification of every verified value, including Derived values. Cite the
inputs and the transformation tier. Chart geometry may
approximate coordinates for display. The accessible table, tooltip, source
and export preserve the exact typed values. Show too-large and unsupported
states with a permitted table fallback. Never quietly substitute a different
revision or partially rebind a denied projection.

On validation, finalization, table retrieval, CSV export, preview, render,
share and publish, use the exact artifact and dataset revisions. Enforce
tenant and current actor scope, artifact visibility, the effective
data-use grant for this purpose and current
permission over **all** flattened lineage roots and fields. A previous grant,
artifact ownership, a signed cursor, possession of a ref or a message in
the user's history supplies no independent data access. Withhold the entire
block if a required root, a source revision, classification, row policy or
permission check is missing or denied. Return an opaque 404 for unknown,
expired, revoked, wrong-owner or foreign references. Treat verification
outage as unavailable and clear stale cells. Reapply the same handling to
copies, revisions, downloads, branches and headless audiences. Later
publication cannot repurpose ongoing view access. The selected policy for
[#1053](https://github.com/k-sandhu/lumen-copilot/issues/1053) governs export
and publish per audience. Audit only opaque refs, fixed outcome and trace
metadata, with no data values, query inputs or runner payloads.

### 2. App-owned rendering, accessibility and export

Use the app's lazy-loaded React renderer with app-owned SVG for bar and line
charts, plus native HTML table and KPI renderers. Add no chart library. SVG
contains fixed app-created primitives and escaped text, with no inline event
handlers, external references, `foreignObject`, CSS received from a model or
image links. Use Lumen theme tokens, 4.5:1 normal text contrast and 3:1
essential graphic/control contrast, with a non-color series identifier. Serve
the prose and controls without waiting on the chart component. Cap the lazy
presentation chunk at 30 KiB gzip incremental and add zero bytes to the
eager chat entry bundle. Verify the built manifest. As a release target on a
named midrange reference device, use p95 at most 100 ms from in-memory DTO
to visible chart with 100 rows × 4 series, and record CPU/device/browser,
sample count and network separately.

Every chart includes an accessible name, description and an obvious
accessible HTML table toggle exposing every plotted cell, source and unit.
Use real headers and captions, explicit sort/status labels, stable focus,
left/right movement among points with a single tab stop, keyboard activation
for source inspection, touch controls and non-hover focus affordances.
Support 200% zoom, narrow viewports, screen reader announcements and
`prefers-reduced-motion`. No essential value depends on an animation, pointer
or color alone. Use [WCAG 2.2](https://www.w3.org/TR/WCAG22/) for the release
tests.

Offer an explicit, audited CSV download from the authenticated parent after
fresh export authorization. Stream a bounded permitted projection from the
server as a download with `private, no-store`. Reuse verified typed encoding,
quote fields, escape embedded quotes and prevent untrusted headers and text
cells from being interpreted as formulas. Neutralize spreadsheet operator
prefixes after leading whitespace/control handling, including Unicode
variants found in verification, and preserve a canonical one-field boundary
despite separators, quotes and newlines. Server-generated canonical numeric
values can use numeric encodings. Validate intended spreadsheet clients,
including save/reopen. Where an input cannot be safely represented, withhold
CSV with a clear status and retain the exact authorized table. The download
has no hyperlinks, formulas, role changes or external delivery. Follow the
[OWASP formula injection guidance](https://owasp.org/www-community/attacks/CSV_Injection).

### 3. Atomic WebSocket blocks and authenticated reload

Add `type: "event", name: "ui_block"` to the existing envelope. The data
contains `schema_version`, `messageId`, server-generated UUID `block_id`,
`artifact_ref`, `dataset_ref` and the validated `spec`. Use the draft's
strict property allowlists. Store only refs, validated spec and versioned
block identity on `messages`. Scope the spec and the artifact revision
transactionally to that message. Artifact descriptors store lineage refs
and spec without copying rows, generated source code or token-like session
credentials. Keep up to four blocks and 8 KiB descriptor JSON per message.
No raw rows in the message, WS event, assistant memory, prompt cache,
telemetry, client persistence or replay buffer. Generated follow-up prose
can refer to a block without restating its protected values.

Discard staged blocks if a turn retracts or fails. Only after final context
and access checks and successful final message/artifact commit may the
publisher emit events. Emit each block as one complete committed snapshot
before `done`. No `ui_patch`, partial spec, post-terminal block or speculative
block. A committed block is unaffected by a retraction of uncommitted text.
Serialize cancellation with final commit using the existing run boundary.
Deduplicate replay by `(messageId, block_id)`, retaining the existing
`streamId`/sequence order. Handle a missing event or rolling deploy through
authenticated history and the same artifact reader. Old clients ignore the
event, and unsupported versions retain a plain fallback.

Use `GET /artifacts/{id}/table?revision_id=<artifact revision UUID>` for every
live or restored render. The server reads the artifact revision's stored
descriptor and obtains its exact dataset revision. Browser fields, event
data or a cursor cannot change the authorized projection. Page cursors bind
the actor, tenant, artifact and dataset revisions and projection, with fresh
checks each time. Return typed projected values and source cell refs, with
`private, no-store`. Keep active results in component memory only. On an
account/session change, unmount, visibility loss, access invalidation or
refocus that requires a new grant check, clear stale results before loading.
Discard late responses by authorization generation. Render a redacted
placeholder on 404 without labels, values or identifiers from the denied
block. Reopening performs a new read. Exclude SQL, values, tokens and
widget documents from API URLs and browser/router state.

### 4. Tier 2 uses a separate origin and a bounded app interpreter

Serve an immutable Lumen-authored shell on a separate cookieless
**registrable domain**. It has one versioned fixed bootstrap path, no API,
authentication, user file hosting, redirects, storage gateway or service
worker. A release identifies the fixed bundle hash. Parent constructs the
URL from deployment config only. Serve no parent cookies on the widget
domain. Refresh cookies on the main host remain host-only, HttpOnly,
SameSite=Strict and Secure in production. Parent APIs reject the isolated
host and opaque origin for credentialed cross-origin access. Validate WebSocket
Origin for browser sessions and keep CSRF protections on state changes.
Serve the shell in an iframe with `sandbox="allow-scripts"`,
`referrerpolicy="no-referrer"`, a meaningful title and no additional sandbox
permissions. Deny device, clipboard and geolocation capabilities through
Permissions-Policy. Local fixtures must use distinct test registrable domains
and equivalent policy.

Use enforced HTTP policies, with exact deployment authorities substituted.
The parent should retain only its explicit owned API, asset and media origins.
Chat Markdown removes image nodes or displays a plain link. Parent `img-src`
allows only the app and approved first-party image/media endpoints; any
authorized attachment image is delivered through the existing audited media
boundary. Untrusted text, templates and Markdown cannot pick an image source
or poison an approved route into redirecting to an outside destination.
`frame-src` permits only the exact widget-host bootstrap and recognized shell
versions. The path never accepts user-controlled query, fragment or redirect
targets. Only the trusted shell controls the child document and never issues
or handles a navigation request from a widget. Do not rely on the sandbox or
CSP alone to prevent self-navigation. Preserve these controls when building
the parent policy for dynamic styles, avatars and other existing UI.

```http
Content-Security-Policy: frame-src https://widgets.example.net/v1/host.html; img-src 'self' https://media.example.com; object-src 'none'; base-uri 'self'; frame-ancestors 'none'
```

The child serves the following policy. Replace the sample parent origin and
hash when deploying. Only the trusted, hash-allowed bootstrap may execute in
the window. It creates a dedicated Blob Worker from Lumen's compiled, fixed
interpreter; no widget bytes become JavaScript or a Blob URL. The Worker
inherits the child CSP constraints. Revoke the object URL after startup and
terminate the Worker on teardown. Retain `worker-src blob:` for the one
trusted startup path; widget data has no Worker creation opcode. Apply
`Referrer-Policy: no-referrer` and `X-Content-Type-Options: nosniff`.
Use [CSP Level 3](https://www.w3.org/TR/CSP3/#directive-frame-src) and the
[HTML iframe sandbox model](https://html.spec.whatwg.org/multipage/iframe-embed-object.html#attr-iframe-sandbox)
as checks against the browser's actual behavior.

```http
Content-Security-Policy: default-src 'none'; script-src 'sha256-<bootstrap hash>'; style-src 'sha256-<stylesheet hash>'; worker-src blob:; connect-src 'none'; form-action 'none'; frame-src 'none'; img-src 'none'; media-src 'none'; object-src 'none'; base-uri 'none'; frame-ancestors https://app.example.com; sandbox allow-scripts
```

Tier 2 v1 supports generated dashboards and small apps through a versioned
declarative view/state/action spec. Closed operations cover bounded layout,
input controls, read-only display, filter, selection and drill down. Ship
one allowlisted Lumen interpreter and literal text binding in the shell.
Keep raw generated or third-party HTML, CSS, scripting, dynamic imports,
external URLs, WebAssembly and general evaluation outside v1. A Worker
receives typed, bounded widget state and can only emit validated render
instructions. The trusted shell builds native DOM from those instructions.
Content cannot create an iframe, link, form submission, script, image,
worker, navigation or popup. Fixed membership and expression limits bound
the interpreter before evaluation. In v1, the widget gets only approved
public/demo projections or curated non-sensitive projections explicitly
allowed for this purpose by each lineage root. Apply the same purpose checks to subsequent filters and drill-down actions.
Keep sensitive live database
data entirely out of Tier 2. User access to the underlying values is a
necessary check and is insufficient for a widget data grant.

#### Bridge and approvals

The parent owns a session-scoped `MessageChannel`. Bootstrap accepts only
the exact registered `iframe.contentWindow` as `event.source`, confirms the
expected shell load and opaque `event.origin === "null"`, then transfers
one fresh port with a cryptographically random 128-bit instance nonce.
The child verifies `event.source === window.parent` and the configured exact
parent origin. Opaque-origin bootstrap transfer uses `targetOrigin: "*"` only
for the bounded hello and port. It carries no application data or token.
Reject unknown fields, invalid nonces, generations, duplicate request IDs,
oversized messages and stale or replaced ports. The source check and port
are required; a `"null"` origin alone establishes no identity. After
bootstrap use the specific transferred port for versioned JSON-RPC 2.0.
Permit only typed heartbeat, read-projection, resize, composer suggestion
and confirmation-intent messages with current capability and per-action
authorization; deny arbitrary tool names, URL fetch, DOM, file, auth,
storage or network proxying. Parent scopes every read to the currently
selected artifact revision and allowed widget projection. It sends no
credentials, message history, raw lineage graph or unrelated artifact
metadata. See the [HTML messaging rules](https://html.spec.whatwg.org/multipage/web-messaging.html).

The parent displays any consequential confirmation in app-owned chrome
outside the frame. Bind the confirmation to the trusted action, current
user, exact target, summary, inputs and current authorization. In v1 the
bridge offers no consequential write, export or share capability. Display a
widget's draft suggestion as plain text in the composer only after a
deliberate parent-controlled gesture. Require a separate human Send action.
Never treat widget text, a pretend dialog, a widget button or any synthetic
activation as approval. Clear draft suggestions and confirmation state at
the same generation boundaries as results.

#### Resource limits and stop

Limit each mounted preview to a single Worker, at most two visible hosts
per tab, a 64 KiB validated view spec, 128 UI nodes, 8 levels of nesting,
32 controls, 50 rows and 12 columns per read and a 64 KiB projection
response. Each bridge message is at most 64 KiB and serialized with at
most one pending read per instance. Allow at most ten bridge requests
per instance per second and one projection read per second. Count every
attempt regardless of policy result. Limit a Worker operation to 500 ms,
heartbeat every second and tear down after three missed ticks. The
trusted frame watchdog checks Worker progress. The parent independently
checks frame progress and handles Stop, hide, navigation, permission change
and unexpected load. Close the port, abort authorization and projection
fetches, revoke object URLs, terminate the Worker and remove the iframe.
Fence all late replies by generation. Allow a user to restart a failed
preview with fresh authorization. The browser cannot guarantee hard CPU
or RAM caps or exact watchdog scheduling, especially when background
tabs are throttled. Suspend previews when not visible. Rollout requires
real supported-browser tests for responsiveness and isolation. Use the
[HTML Worker termination rules](https://html.spec.whatwg.org/multipage/workers.html#dom-worker-terminate).

### 5. Future MCP Apps reuse the host

MCP `ui://` resources remain out of v1. When separately approved, map the
host-facing MCP Apps extension through the same isolated origin,
descriptor revisioning, bridge capability checks, approved data projection,
parent confirmation, provenance, cancellation and audit. Treat fetched
resources as untrusted typed content. A future renderer for MCP-authored
active HTML requires a separately reviewed containment proof and browser
matrix before admission. Refuse an embedded resource whose requested
network, capability or persistence cannot be represented under the existing
limits. No second iframe host, automatic UI execution, new direct API or
credential pass-through. Use the
[official MCP Apps host protocol](https://apps.extensions.modelcontextprotocol.io/api/documents/overview.html)
when designing that adapter.

## Consequences

This decision unblocks [#533](https://github.com/k-sandhu/lumen-copilot/issues/533)
and [#1016](https://github.com/k-sandhu/lumen-copilot/issues/1016) at the
architecture level. Freeze the production schemas separately before parallel
implementation. Tier 1 ships first. Tier 2 requires a separate production
origin, collected CSP headers and cross-browser enforcement evidence. If a
browser or deployment cannot enforce these boundaries, disable its Tier 2
preview and preserve the accessible Tier 1 or passive artifact path.
Generated HTML/SVG and Mermaid preview, third-party deployments, MCP Apps
and raw active content remain separate decisions.

### Required negative tests

Run all supported desktop browsers and mobile widths against isolated
synthetic data with two users and two tenants. Use real HTTP, browser
network recording and server audit read-back. CI also validates the schema
draft structure on freeze and checks the production bundle budget.

| Attempt or transition | Required result |
| --- | --- |
| Remote Markdown image, CSS/image URL, remote font, markup/base/media element or SVG link | No outbound request. Render inert text or an explicit permitted link. |
| Widget self-navigation, redirect, nested frame, popup, top navigation, import, fetch, socket, form, clipboard or storage | Deny operation and record no outbound request. Verify that the interpreter exposes no such action and that enforced browser policies block the underlying classes of resource load. An unexpected load resets and tears down the preview. |
| Fabricated chart arrays, invented KPI, arbitrary spec or formatter, unverified field, string-as-number or unknown type | Refuse before block commit. Display no implied numeric value. |
| Revoked dataset, deleted revision, foreign ref, invisible field/root, cursor replay across principal or substituted latest revision | Clear results, return opaque 404 and audit. No data in replay or accessibility tree. |
| Consent lookalike, forged message source, same opaque origin in another frame, old port/generation, duplicate or oversized JSON-RPC | No write, auto-send, privileged read or user confirmation. |
| Generated active HTML, SVG or script in a label, cell, dialog or Markdown body | No DOM injection, script execution, styling or unrestricted URL. |
| Rejected final answer, Stop during finalization, missing or duplicate event, client replays after cancellation/account switch | Show only committed, currently permitted blocks. No late data and no UI diffs. |
| Sensitive projection sent to a widget, fabricated public classification, or old grant used on export/share | Withhold the entire result and preserve the denial audit. |
| Spreadsheet-like text, mixed separators, quoting, newlines, whitespace and Unicode | No formula evaluation or additional cells on import/reopen, or withhold unsafe CSV. |
| Worker stall, oversized projection, repeated messages, focus change, tab hide or stalled fetch on Stop | Bound work, cancel and remove the preview, expose accessible recovery and discard late results. |
