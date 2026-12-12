# Spec 0044 — Ask a database or run a read-only query

[Issue #1039](https://github.com/k-sandhu/lumen-copilot/issues/1039) uses the
governed PostgreSQL service from #1038 and its bounded SELECT grammar. Only
operator-configured read-only views are supported. Default to an empty catalog.

## Working with a source

Open a [live PostgreSQL connector](0051-admin-database-catalog.md) from
Sources or enter the query editor from chat. Choose a connection and view
explicitly. A selection made in Sources carries through only after the editor
rechecks current access. If that check fails, withhold the previous results
and never substitute a different connection. List readable logical aliases
alongside humanized labels, types, units and available operations. Never send
credentials, deployment details, internal tables, policy columns, grants or
physical identifiers to the browser or model. Recompute discovery from current
tenant, source identity, memberships and column grants. Omit inaccessible
entries. An unavailable membership check must fail closed.

Use a named query parameter such as `:region` for a filter. Provide an
editable statement and typed JSON parameters, a keyboard Run action, Stop,
and a deliberate retry. Parameter names are lowercase. Restrict integer input
to the exact JSON range from −9007199254740991 through 9007199254740991.
Pass decimals as strings.

## Planning

A user can draft a read in the dedicated workspace using these exact local
forms. The matcher accepts case-insensitive words, spacing and one optional
trailing question mark.

- `show <column>` selects one column. Use commas or `and` to select up to
  sixteen approved columns. The parser accepts an Oxford comma.
- `how many rows` counts the rows visible in the chosen view.
- `total <column>` and `average <column>` require an authorized numeric column
  marked aggregatable.

Match each requested field against its logical alias or its humanized label.
Refuse duplicate, ambiguous or unavailable fields and any extra clauses or
constraints. Use the SQL editor for filters, ordering, grouped calculations
and other supported SQL. The local planner never invents filter values. It
applies the tenant's dedicated draft policy, keeps the chosen source and view,
and returns an editable draft only after compiler and authorization checks.
Execution still requires a deliberate Run action. A provider-backed planner
remains disabled pending the admission and usage accounting boundary in #1064.
No database content enters the general chat transcript, web search, personal
memory or browser persistence.

## Execution, evidence and privacy

Recheck access at execution and for every continuation. Repeat the grant and
source identity checks after a queued read and withhold the entire response
on changes. Never publish a cursor for those rows. Bind the selected
view to the parsed statement. All queries use the same process-scoped
connector, deadlines and data budgets as #1038. Interpret Stop as aborting
the current HTTP request. Detect disconnect after reading the body, cancel
and await the operation, including connection cleanup. The server deadline
applies even if a proxy hides the disconnect. Ignore late responses on stop,
new request, changed selection, permission loss, account change or unmount.

Render a compact answer from returned cells with keyboard-accessible references
to the table. A reference identifies the evidence ID, current page, row and
output column. Keep the executed statement and parameters with the result.
Mark null values, exact numbers, time zone, first execution time, latest page
time, elapsed milliseconds and truncation explicitly. Pages can reflect source
changes. No unsupported extrapolation or automatic export. Display large
integers and exact decimals losslessly as strings. Restore hidden result and
schema panes and resize them independently. On reopening, require fresh
authorization and a new read. Clear stale data before rechecking on refocus.

All routes require authentication. Return private, no-store responses, use
problem responses with no sensitive echoes, and audit catalog, planning,
execution, denial, cancellation and dependency failure without recording
questions, SQL, parameters or cell values. Keep private inputs out of URLs,
automatic telemetry and error reporting, even when trace payload capture is
enabled. Apply disconnect cancellation to planning and query execution alike.
The request body carries all scope.
Verify generated types, access revocation, manipulated input, absent policy,
precision, bounded output, cancellation, source failure, keyboard and mobile
use. Use isolated fixtures and disposable databases for live verification.

## Private database turns in chat (#1086)

Choose an authorized logical connection and view from the catalog for one
turn. Only this explicit mode binds the read-only T0 tools. The local planner
uses the same approved question forms and policy as the editor. Preview and
edit the exact SQL and typed parameters before Run. No model may supply the
scope or consent. Use the private POST operations under /database/chat in
OpenAPI. Stop aborts the request and uses /database/cancel with the fresh
operation ID. Ignore late responses and clear on account or scope change.

Return at most ten rows from one bounded read, without a continuation. Bind
each displayed value to a server-issued dataset_cell locator in row-major
order. The immutable page is authenticated and encrypted for the requesting
tenant and account. It lasts at most five minutes in the active turn. Recheck
current grants, mapping, control revision, policy and field scope before
release and on every citation open. Reject altered, expired, foreign or
revoked evidence with an opaque 404 and withhold the entire dependent answer.
Never substitute a new read. Keep questions, SQL, parameters, snapshots and
cells out of tool traces, model context, replay, memory and general chat.
Reload, share and export omit the private turn entirely. Durable datasets and
cross-turn reuse remain gated on #1058 and #1059. Live deployment still
requires the ADR-0037 controls.
