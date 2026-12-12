# ADR-0037 — Live database access across enterprise networks

**Accepted decision for [#1052](https://github.com/k-sandhu/lumen-copilot/issues/1052) · 2026-12-11**

Extends [ADR-0035](0035-direct-postgres.md) and amends the discovery rules
in [ADR-0019](0019-connector-sdk-and-oauth.md). The [security invariants](../specs/0004-security-and-domain-invariants.md)
apply to every page, tool invocation, exported result and background delivery.

## Rollout boundary

The PostgreSQL service in #1038 implements an initial, disabled-by-default
adapter. It has no general-purpose connection-test route. Its check against
the literal application database address is insufficient for network isolation.
Keep live targets disabled outside disposable environments until the network,
role, audit and cancellation gates below have passed for that deployment.
The workspace in #1039 may ship with an empty catalog. A reviewed connection
policy is required even for a pilot. Reverting to the empty target set stops
new admissions. Revoke outstanding leases and close existing connections on
policy removal. Never fall back to a broader tenant role.

## Ownership and capability discovery

Source adapters stay under `backend/app/connectors/`. The existing PostgreSQL
module and the compiler remain the first implementation. Use a query-only
protocol, `QueryConnector`, beside the existing sync protocol. Its operations
are capability discovery, metadata inspection, bounded read and cancellation.
Results carry domain columns, exact typed values and an execution receipt.
Application repositories in `app/db/` store records owned by Lumen. They
never accept an external DSN or open a source session.

When introducing the second dialect, register SQL implementations under
`connectors/sql/` with an explicit versioned capability manifest. Amend
registry discovery and conformance in the same change. A legacy package
exporting only `CONNECTOR` remains sync-only. A query-only package supplies
a typed query factory and declares no sync capability. A dual adapter must
pass both suites. Validate once at startup, reject missing factories, unknown
capabilities and duplicate identifiers. Filter by capability before resolution.
No implicit sync, ingestion, indexing or SQL fallback. The present flat module
is composed explicitly until registration lands.

## Threat model and authorization

Treat users, model output, documents, query values, DNS responses, source
errors and returned cells as untrusted. A connector operator owns approved
hosts, trust roots, least-privilege credentials, view definitions, page keys
and the mapping from Lumen principals to source identities. Tenant admins may
narrow a registered catalog. They cannot authorize a network destination.
Resolve the authenticated account, current tenant and groups, enabled target,
source identity, column grants and view generation again for each read.
An unknown, disabled, foreign or unmapped scope returns the same opaque 404.
A failed authorization lookup returns a dependency error and opens no source
connection. No administrator override for data access.

* First release uses curated security-barrier views with a dedicated view
  owner limited to the approved projection and rows. The login has SELECT
  only on approved views, no base-table grants, memberships, creation rights,
  ownership, superuser or BYPASSRLS. Scope credentials to a tenant and an
  authorization partition that is safe even if a predicate is omitted.
  A shared view that would reveal another principal's rows without the
  compiler's filters is ineligible. Keep bound tenant and principal predicates
  as an additional check. Verify view, role, column types and permissions at
  admission and again on the live connection.
* Later, support delegated per-user source credentials and security-invoker
  views with native row policies. Require verified identity binding, short
  expiries, a role that cannot bypass the policies, and negative probes for
  every supported dialect. Never silently substitute service credentials.
  See [PostgreSQL view permissions](https://www.postgresql.org/docs/16/sql-createview.html)
  and [row security](https://www.postgresql.org/docs/16/ddl-rowsecurity.html).

## SQL and connection controls

Use the narrow typed parser from #1038 for PostgreSQL. For additional dialects
use a pinned SQLGlot parser configured with the exact dialect and translate
only recognized nodes to a closed internal grammar. Require one complete read,
one allowed view, explicit columns, allowlisted comparisons and aggregates,
named typed bind parameters, deterministic ordering and a server-imposed
limit. Re-emit from validated nodes with dialect-specific identifier quoting.
Never forward original text. Reject unsupported tokens, lossy transforms,
comments, unions, subqueries, CTEs, locks, hints, writes, arbitrary functions,
file or network access, external tables and export operations. No retry in
another dialect. Require the server's read-only transaction mode, a fixed
system search path, statement deadline, row and byte caps and connection
retirement on failure. A dialect without equivalent controls is unavailable.

Accept only operator-defined structured fields. Resolve the exact normalized
FQDN and port under an explicit allowlist, follow bounded DNS chains and
validate **every** A and AAAA result against permitted destination CIDRs.
Normalize mapped IPv4. Reject the entire resolution on uncertainty or any
disallowed result. Hard denials take precedence over every grant, including
unspecified, loopback, link-local, multicast, metadata endpoints, cluster
service, node and pod ranges, control planes, internal identity services and
all Lumen data-plane addresses, including aliases for Postgres, Redis,
OpenSearch and object storage. Require the complete environment inventory.
Private VPC routing must be explicitly approved and independently enforced
by outbound network rules. No environment proxies, redirects, Unix sockets,
DSN options, automatic discovery or cleartext fallback.

Pin the selected IP to the connection while retaining the original hostname
for SNI and full certificate verification. For libpq supply both host and
hostaddr with verify-full, as documented in the
[connection parameters](https://www.postgresql.org/docs/16/libpq-connect.html).
An adapter unable to prove equivalent pinning and name verification stays
disabled. Resolve and validate anew for each physical connection. Retire
sessions on policy or trust changes. Use bounded waits, total deadlines,
frame and output budgets, and per-tenant and per-source concurrency limits.
Connection tests require admin privileges, rate limits and audit. Expose a
uniform unavailable response without DNS, network, certificate, identifier,
SQLSTATE or driver details. Classify server errors internally by an allowlist
of fixed categories. Cast failures and unsupported source expressions cannot
echo literals, positions or row contents.

## Evidence, cancellation and scheduled execution

Record a versioned tenant-keyed HMAC of canonical SQL structure and a
separate keyed digest of canonical typed parameters. Include the key version,
actor, opaque source and execution IDs, outcome, elapsed time, row count and
truncation in durable audit. Never log SQL, literals, cells or provider errors.
If retained for replay, exact logical SQL and parameters belong only in
encrypted tenant- and owner-scoped `query_runs`, subject to retention, fresh
authorization, deletion and audit. No SQL in URLs, general assistant history,
model traces or caches. Persist governed datasets and lineage separately under
#1058 and #1059. Evidence references identify immutable revision, row and
column, and are withheld on revocation.

Assign each run a durable scoped ID and deadline. Stop in chat (#574), HTTP
disconnect, explicit cancel, expiry and source disablement all request the
same idempotent transition. Stop issuing pages, signal the owning adapter,
cancel the statement, retire the connection and confirm termination before
releasing its budget. Fence late completions by run generation. If the source
cannot confirm cleanup, retain a pending state, prevent delivery and reconcile
until a terminal result is proven. #1064 owns distributed limits and recovery.

Headless execution is disabled until an explicit owner confirms a schedule,
source, query, budget and recipients. Recheck owner identity, current grants,
source identity and policy at each run. Before delivery verify each recipient
independently against every lineage root. A shared list, prior result or
historical approval never supplies data access. Withhold on any ambiguity.

## Required verification corpus

| Boundary | Negative fixture | Observable result |
|---|---|---|
| Discovery | Unknown capability, duplicate adapter, missing factory | Startup rejects the manifest |
| Identity | Unmapped principal, changed group between pages, cross-tenant cursor | No unauthorized rows, denial recorded |
| Source | Privileged role, direct base grants, unsafe view or wrong column type | No result cursor created |
| Grammar | Multi-statement input, file or network functions, writable CTE, cast error | No unsupported execution or private error text |
| Network | Mixed DNS answers, changed resolution, internal alias, metadata IP, wrong certificate | No connection outside the pinned approved destination |
| Resources | Slow handshake, oversized frame, queue saturation, repeated Stop | Bounded resources and one verified terminal outcome |
| Delivery | Revoked owner or recipient, changed lineage, absent audit writer | No delivery, no private trace or cache entry |

Run the corpus against disposable fixtures before enabling each adapter.
#1063 owns the managed catalog, #1064 the operational enforcement gates and
#1065 the next adapter. This decision itself provisions no connections.
