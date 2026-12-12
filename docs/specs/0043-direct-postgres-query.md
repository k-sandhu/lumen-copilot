# Spec 0043 — Governed direct PostgreSQL queries

[Issue #1038](https://github.com/k-sandhu/lumen-copilot/issues/1038) delivers
the query compiler, governance service and PostgreSQL connector described
in [ADR-0035](../architecture/0035-direct-postgres.md). The service exposes
a backend capability for #1039. The service has no public REST or tool
registration in this change.

## Operator policy

A target is disabled unless explicitly enabled. Its opaque alias resolves to
one operator-configured host, port, database, login and TLS trust configuration.
Targets belong to a tenant. A view alias resolves to a fully qualified
PostgreSQL view. Each view has operator-declared columns, data types, units and
precision where known. The operator declares which columns can be returned,
filtered, ordered and aggregated and a stable unique sort key for detailed
rows. Row policies bind a tenant and an operator-issued source identity for
the signed-in user. A view grant applies to an explicit user or one of their
current groups and lists the columns that grant permits. A grant does not
replace the tenant or source-principal row checks.

The service resolves the caller's tenant and memberships on every attempt,
including continuation pages. A missing grant, missing source identity,
unknown target or view, policy lookup failure or an unavailable safe database
role yields a content-free denial or dependency outcome. Tenant and principal
values, credentials and physical names are never supplied by the model.
Only the target alias, the logical view in the query, authorized logical
column names and query evidence can be disclosed to upstream callers.

Deploy operators set `DIRECT_POSTGRES_TARGETS` to a JSON array through the
application secret configuration. Its default is an empty array. A target
needs `alias`, `generation`, `tenant_id`, `host`, `database`, `role`,
`password`, `source_principals` and `views`. Set `enabled` explicitly.
Each view needs a logical `alias`, physical `schema` and `relation`, hidden
`tenant_column` and `principal_column`, `page_key`, `columns` and `grants`.
Keep the stable key unique within each caller's scope. The source login needs
connect, schema usage and select on the configured views. Remove inherited
`PUBLIC` privileges that permit creating schemas, temporary objects or
writing data for that login. Use the service's trust store or specify an
absolute `ca_file` for the deployment's PostgreSQL certificate authority.
Increment `generation` when rotating a connection or changing its view
definitions outside the application configuration.

## Accepted query

The subset includes a single `SELECT` from one logical view with named,
explicit columns, optional `WHERE` predicates joined by `AND`, optional
`GROUP BY`, and `ORDER BY`. Predicates compare a logical column to a
typed named parameter with `=`, `!=`, `<`, `<=`, `>` or `>=`, or test
`IS NULL` and `IS NOT NULL`. Aggregate operations are `COUNT(*)`, `COUNT`
of an authorized column, `SUM` and `AVG` on numeric columns, and `MIN` and
`MAX` on numeric or temporal columns. Aliases use identifier syntax and
must be unique within the output. All referenced columns need the matching
column permission.

The parser validates the whole statement, then the compiler renders only
validated nodes and quotes identifiers from the operator's allowlist.
Bind values with asyncpg parameters. Reject spare or missing parameters,
inferred values, extra statements, comments, joins, subqueries, arbitrary
functions, unbounded ordering, write or export syntax and unknown constructs.
Detailed results order by the supplied permitted columns and the configured
unique view key. Grouped results use their grouped columns as tie-breakers.
Each grouping column needs order permission because it participates in the
result order, even without an explicit `ORDER BY`.

## Execution and evidence

Run each page using a separate least-privilege read-only transaction. Bound
connection count, waiting count and total elapsed time. Use a server deadline,
limit rows and transferred result bytes, and retire the connection on timeout,
cancellation or error. Reject a statement that cannot be executed within the
budgets. An oversized row returns a truncated result without transferring its
original field text into the response. Lock the configured view in access-share
mode, then verify its catalog types before opening a results cursor. Accepted
source types are `text` or `varchar` for text and hidden scopes, `int2`, `int4`
or `int8` for integers, `numeric` for decimals, `bool` for booleans, `date` for
dates, and `timestamptz` for timestamps. Incompatible changes fail closed before
retrieving row data. Cast unsupported source types in the operator-owned view.

Respond with typed column metadata and rows, preserving decimal precision and
distinguishing null, dates and timestamps. Return timestamp values in UTC and
include the operator-declared display timezone when applicable. Include
truncation, an execution timestamp and a stable server-issued evidence ID.
A bounded signed cursor carries the next position, query identity, first
execution evidence and authorization state. Reauthorize on each page and
invalidate cursors on policy or configured generation changes. Each page
reflects source data at its execution time. Concurrent edits can move rows
between pages.

Audit allowed, denied and failed attempts with the safe logical scope, elapsed
time, outcome, count and evidence ID where available. The existing audit sink
commits the event independently of the caller's answer transaction, so an
answer rollback does not erase a source read or denial. Omit credentials, raw
SQL, parameters, cell values and provider error bodies. No result rows are
written to the application database.

## Verification

Test parser rejections and typed compilation offline. Use one disposable
PostgreSQL database and a restricted login to verify rows, columns, precision,
temporal data, nulls, pagination, reauthorization, revocation, bounded
concurrency, deadlines and teardown. Test transport configuration and the
separate loopback fixture path. Use no external database credentials or data.
