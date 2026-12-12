# Spec 0049 — Bounded and cancellable live reads

[Issue #1064](https://github.com/k-sandhu/lumen-copilot/issues/1064) extends
[spec 0044](0044-database-workspace.md) and follows
[ADR-0037](../architecture/0037-governed-query-boundary.md). All database
targets remain off by default. No new outbound credentials or destinations.

## Actor and execution identity

A workspace page read can supply a fresh random UUID as `operation_id`
to support explicit Stop. Never use it as a permission, evidence handle,
remote session name or audit event ID. Use a server-issued execution ID
and a unique key over tenant, owner and operation. Older callers omitting
the token receive the same limits and disconnect behavior. No automatic
read retry on transport failure, conflict or cancellation. Each page,
manual retry and future governed tool invocation needs a new admission.
No raw input, output or grants in queue state, audit, error detail or URLs.

The owner can POST the operation ID to `/database/cancel` in addition to
aborting the request. Use an opaque identical response for unknown and
foreign operations. Only the caller's operation can change state. Fence a
Stop that arrives first with an owner-bound, short-lived cancellation
record. A repeated cancellation is idempotent. Report `requested` while
an operation may still be running and `settled` only for a known terminal
operation. Do not imply that an unknown operation has stopped. No private
results can return on this route. Check authorization for every command.
Protect the UI against late replies after Stop, sign-out or a new request.
Use the same cancellation path on deadline, disconnect and, when enabled
under #1086, the governing chat task's cancellation.

Settled confirms terminal state with any required cleanup verified. A
completion can win the race. Look up owned operations before limiting
unknown tokens so explicit Stop retains priority. Keep early cancellations
for 60 seconds, limited to 32 per actor and 512 per tenant within that
minute. Refuse additional unknown tokens with a busy response. Expire
them transactionally on subsequent admissions and Stop requests.

Use these stable Problem codes without details from the source.

| Status | Code | Meaning |
| --- | --- | --- |
| 404 | `not_found` | Missing, inaccessible or paused source |
| 409 | `database_control_stale` | Read the controls again before changing state |
| 409 | `database_operation_conflict` | Duplicate or pre-stopped token |
| 409 | `database_stopped` | Operation cancelled or fenced by pause |
| 503 | `direct_query_busy` | No queue or early cancellation capacity |
| 503 | `direct_query_timeout` | Query deadline passed before a page could be released |
| 503 | `database_daily_limit` | UTC day quota exhausted |
| 503 | `database_cleanup_pending` | Result withheld until termination is established |

## Admission

After scope and grammar checks, serialize short allocation transactions
per tenant in the application database. Apply forced row security.
Bound concurrency, queue depth and UTC daily executions independently
for the actor, tenant and operator-defined source. Charge a daily attempt
when execution is admitted, even on failure. Reservations and daily
counts cannot reset on restart, process change, policy toggle, duplicate
request, pagination or retry. Refuse busy or exhausted work before opening
a remote connection. Queue only a bounded number of waiters. Never hold
a row lock, leased application connection for admission, or source
connection while queued. A single monotonic budget spans queue, connection,
inspection, execution, read-back and final authorization. Expiry withholds
the page. Cleanup and terminal recording still run after expiry. Persist
the absolute deadline for recovery. Pending cleanup consumes capacity.

Apply the tightest row, byte and duration budgets from all three scopes.
Existing operator configuration bounds the source. Conservative default
actor and tenant limits can only be narrowed within validated deployment
ceilings. Preserve the local driver guard as defense in depth. Apply a
fresh control and authorization check after queueing and immediately
before releasing a page. The local exact-form planner has zero automatic
retries. Any future model path must use the same admission boundary,
spend the original answer budget and allow at most two sanitized repair
attempts. Never return database diagnostics or estimates to the planner.

Set the actor and tenant ceilings with `DIRECT_QUERY_ACTOR` and
`DIRECT_QUERY_TENANT`. Each takes a JSON object with `concurrency`,
`queue`, `timeout_seconds`, `rows` and `max_bytes` keys. The default
actor limits are two concurrent operations, four waiters and 500 daily
admissions. The default tenant limits are eight concurrent operations,
16 waiters and 10,000 daily admissions. Set the daily limits separately
with `DIRECT_QUERY_ACTOR_DAILY` and `DIRECT_QUERY_TENANT_DAILY`.
Each target in `DIRECT_POSTGRES_TARGETS` also has its own
`max_concurrency`, `max_queue`, `timeout_seconds`, `max_rows`,
`max_bytes` and `max_daily`.

## Operator stop

Only a tenant administrator may list query controls or pause and resume an
operator-enabled source within the same tenant. Expose its logical name,
paused state, control revision and aggregate active and waiting counts.
Do not imply data access. Require confirmation, submit the revision read,
reject stale changes with 409 and refresh. An administrative pause fences
new admissions and results in the same transaction that invalidates prior
work. Mark active runs for cancellation and refuse queued operations. A
resume requires a fresh revision and cannot resurrect a previous page.
Hide paused sources from discovery and refuse planning and execution,
including a stale direct call. Never enable a target disabled by its operator.
Audit successes, stale changes and denials. Every response is private and
uncacheable.

## Cleanup and verification

Before remote work, reserve an opaque per-execution session identity.
Cancel in-flight PostgreSQL statements through the driver. Roll back,
retire the connection and verify the session has gone before returning
capacity. A connection startup fault may occur after a source session
has opened. Check for its disappearance even when the driver returned
no connection object. If remote cleanup or local settlement cannot be
established, withhold all rows, retain capacity and reconcile by
identity under the same tenant and target generation. Never signal an
unrelated backend.
No assumed success on lease timeout. Emit one content-free terminal
audit in the settlement transaction, even across repeated Stop requests
or a lost commit acknowledgment. Reconcile expired and abandoned work
without relying on an in-memory task registry. A fresh authorized read
checks expired reservations for its configured source before admission.
If that source is unreachable or its generation changes before
disappearance can be verified, the previous reservation still consumes
capacity. Confirm cleanup before retiring or replacing the source
configuration. Apply migration 0062 before starting the new API.

Use two tenants and multiple independent admission clients. Exercise
capacity races, expiry, daily boundaries, stale control revisions, pause
while queued and running, lost acknowledgments, cancellation before
admission, and recovery after process loss. Verify one terminal audit,
no private fields and no leaked remote sessions. Against disposable
PostgreSQL, check a deliberately blocked read, server-side termination
within the cleanup grace period, subsequent slot reuse and teardown.
Measure exact answers on a fixed synthetic corpus with decimal, integer,
date, timezone, null, zero, empty, truncated and restricted cases. Report
attempts, passes, unrun cases, latency and sanitized failures separately.
Any chat or cloud provider evaluation remains unrun until enabled.

### Disposable PostgreSQL checks

Use two empty loopback PostgreSQL 16 databases with the vector extension
image available. Point `DATABASE_URL` at the disposable
`lumentest_query_governor_app` database as `fixture_admin`. Give that
fixture account migration and role creation privileges. Create the
separate `lumentest_direct_postgres` source fixture using the fixture
credentials in `backend/tests/test_direct_postgres_live.py`. Set
`DIRECT_POSTGRES_FIXTURE=1`, `DIRECT_POSTGRES_FIXTURE_PORT` to its local port
and `DIRECT_QUERY_GOVERNOR_LIVE=1`.

```text
uv run --extra dev pytest -o addopts="" -n 0 -q -s tests/test_database_governor_live.py tests/test_direct_postgres_live.py tests/test_database_workspace_live.py
```

The tests apply migration 0062, use an application login subject to RLS,
check the source session from a separate connection and downgrade to
0061. Remove the disposable databases after the run.
