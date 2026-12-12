# Spec 0044 — Ask a database or run a read-only query

[Issue #1039](https://github.com/k-sandhu/lumen-copilot/issues/1039) uses the
governed PostgreSQL service from #1038 and its bounded SELECT grammar. Only
operator-configured read-only views are supported. Default to an empty catalog.

## Working with a source

Open Databases from the workspace or enter the dedicated database mode from
chat. Choose a connection and view explicitly. List readable logical aliases
alongside humanized labels, types, units and available operations. Never send
credentials, deployment details, internal tables, policy columns, grants or
physical identifiers to the browser or model. Recompute discovery from current
tenant, source identity, memberships and column grants. Omit inaccessible
entries. An unavailable membership check must fail closed.

Use a named query parameter such as `:region` for a filter. Provide an
editable statement and typed JSON parameters, a keyboard Run action, Stop,
and a deliberate retry. Parameter names are lowercase. Restrict integer input
to the exact JSON range from −9007199254740991 through 9007199254740991.
Pass decimals as strings. A user can also ask a question in natural language.
The dedicated agent can propose a read with one tool call using only the
question and the selected authorized schema. Apply tenant model and tool
policy. Use the existing model gateway. Refuse unsupported requests and
validate generated SQL and parameters before returning a draft. Show the
exact draft for editing and explicit execution. Do not let a model select
another connection or silently run a read. No database content enters the
general chat transcript, web search, personal memory or browser persistence.

## Execution, evidence and privacy

Recheck access at execution and for every continuation. Bind the selected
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
