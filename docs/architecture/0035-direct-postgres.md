# ADR-0035 — Direct reads from governed PostgreSQL views

Accepted for [#1038](https://github.com/k-sandhu/lumen-copilot/issues/1038).
The first direct query adapter lives in the existing connectors boundary. A
governance service resolves the caller and current group memberships, compiles
an authorized query and sends it to the connector along with the limits.
[Spec 0043](../specs/0043-direct-postgres-query.md) defines the execution
contract. The chat tool and workspace are tracked in #1039.

## Isolation and execution

Operators configure a named target with its own database credential, public
logical view aliases and an explicit physical mapping. The application database
and tenant request session cannot be used as query targets. The connector
opens a separate PostgreSQL connection to the configured host and verifies the
server certificate and hostname. Plaintext is available only to an explicitly
constructed disposable loopback fixture. There is no production config switch
for plaintext or an arbitrary connection string.

The target login has no elevated or inherited administrative privileges and
has read privileges only on the governed data. Verify the role and view before
the query. Use a read-only transaction with the system catalog search path,
typed driver arguments and a server-side statement deadline. The service also
enforces a total deadline across admission, connection and database execution.
Cancellation rolls back and retires the connection. The target enforces its
own data permissions, and the query adds operator-bound tenant and caller
filters even when the view implements row-level security.

Use a small parsed SQL subset and render its typed nodes against a declared
allowlist. The application never runs supplied statement text. PostgreSQL
read-only transactions are a second enforcement layer. Verify configured column
types against the catalog while holding an access-share view lock through
execution. The application
compiler excludes unapproved expressions, schema or function selection,
writes, exports and multiple statements.

The role and transport decisions follow the PostgreSQL 16 reference for
[read-only transactions](https://www.postgresql.org/docs/16/sql-set-transaction.html),
[certificate verification](https://www.postgresql.org/docs/16/libpq-ssl.html),
[view definitions](https://www.postgresql.org/docs/16/sql-createview.html),
[access-share view locks](https://www.postgresql.org/docs/16/sql-lock.html), and the
[asyncpg connection API](https://magicstack.github.io/asyncpg/current/api/index.html).

## Operational boundary

Reuse the existing audit sink and emit one content-free event per attempt,
including a denial. The connector owns target connections. The service owns
tenant and group authorization and never copies source rows to the application
database. Pagination receipts identify an execution and are bound to the
caller, target generation, authorized columns and typed query. A changed or
revoked policy invalidates a continuation.

Resolve live-read configuration in #1038. Selection and presentation in chat,
workspace UX and provider-specific connectors beyond PostgreSQL are separate
delivery work.
