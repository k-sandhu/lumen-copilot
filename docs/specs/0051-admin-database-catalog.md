# Spec 0051 — Admin database catalog

[Issue #1063](https://github.com/k-sandhu/lumen-copilot/issues/1063) lets tenant
admins manage PostgreSQL connections and curate access to logical views inside
the operator boundary in [ADR-0037](../architecture/0037-governed-query-boundary.md).
The [governed query compiler](0043-direct-postgres-query.md) continues to enforce
source identities, row scope and bounded read-only execution.

## Register and check a connection

In Admin, open Database sources. Choose an operator-approved connection policy,
give the source a recognizable name, and enter its structured host, port,
database, TLS mode and credential reference. The policy belongs to the current
tenant and fixes the destination, login, trust, credential identity and
permitted physical views and fields. Configuration fields must exactly match
its destination and use certificate and hostname verification. The server
resolves the policy-bound, tenant-owned PostgreSQL credential at use time.
The form accepts the reference only. Reads and successful writes return only
logical identifiers, safe display metadata, state and revision. Host, port,
database, login, trust material, credentials and physical mappings remain
server-side after submission. Replacing a credential takes the full structured
connection input again and follows the same checks.

New sources are Ready. Choose Validate connection to run a bounded,
rate-limited metadata probe. The service verifies destination and credential
policy, DNS and address pinning, TLS identity, a least-privilege read-only login,
and the operator-approved view and field definitions. The probe reads catalog
metadata only. Failed checks return a generic reason suitable for operator
handoff and leave the source ineligible. Success records the validated
revision and presents only the approved logical fields for curation. A drifted
source is ineligible until rechecked. A disabled source stays ineligible
through unrelated edits. Retain its logical catalog as an admin record.

Validation and query availability are distinct. The UI displays both. Even a
validated source becomes available to authorized readers only with explicit,
current operator activation under the ADR-0037 deployment gates and the
existing query governor. The default is unavailable. A source policy revision,
privilege drift, activation revocation, disable, or expired authorization must
invalidate any affected query or continuation before publishing data.

## Curate logical views

Choose an approved view and write human descriptions for the view and its
fields. Document units and three-letter currency codes where applicable.
Constrain discoverable, selectable, filterable, groupable, sortable,
model-visible and export policy to the operator envelope. The admin cannot
add physical objects or broaden any policy. Grant explicit logical fields to
current tenant users or groups using the admin directory. Current grants,
group memberships and operator-owned native source identity and row constraints
all apply. Admin status does not grant result access. This issue does not add
export, model use of data, or a means to change the native source identity.

An example contains a human question and one parameterized logical SELECT.
Verify it using the same bounded compiler and approved logical field policy,
without executing source SQL or exposing rows. Save a logical reference and
the verification revision. Return its question, verification time and verified
or stale status. Do not echo the statement, bind text or bind values. A
material policy or schema change makes affected verification stale.

## Access, revisions and recovery

All operations require a current admin. Unauthenticated calls return 401,
members receive 403 and cross-tenant source lookups return 404. Validate body
and cursor shape strictly. Reject DSNs, alternate TLS modes, unknown fields,
unapproved credentials and endpoints. Send private, no-store responses and
problem details without input values. Audit management and probe outcomes with
safe identifiers and status. Raw connection options, credentials, physical
schema names, SQL, parameters and provider diagnostics are excluded.

List sources in bounded pages with an opaque cursor. Every mutation of an
existing source carries its current revision. Reject stale updates with 409.
The client keeps an editable draft through a conflict and offers a deliberate
reload of the current revision for comparison. Authorization loss immediately
withholds stale content. Form and response state stay in memory and clear when
the principal or tenant changes. A late response cannot switch another
account's selection, disclose details or mark a different source as saved.

Separate the source directory, health and editor. Label every control, provide
specific loading, empty, disabled and retry states, and announce actions and
outcomes. Collapse sections on narrow screens, reusing workspace panel sizing
and visibility controls. Return keyboard focus to the appropriate heading or
control after register, refresh, validation and confirmation.

## Verification

Verify generated types, strict input, cross-tenant and member denial, revision
conflicts, policy narrowing, group revoke, drift, allowlisted metadata,
activation defaults and secret-free outputs and audit. Exercise TLS and
privilege checks against an authorized disposable PostgreSQL fixture with
round-trip validation, disconnect and teardown. Verify keyboard and mobile
flows in Chromium through Ready, Validated and Disabled states, including
conflict recovery and account switches.
