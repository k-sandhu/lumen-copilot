# Spec 0051 — Admin database catalog

[Issue #1063](https://github.com/k-sandhu/lumen-copilot/issues/1063) lets tenant
admins manage PostgreSQL connections and curate access to logical views inside
the operator boundary in [ADR-0037](../architecture/0037-governed-query-boundary.md).
The [governed query compiler](0043-direct-postgres-query.md) continues to enforce
source identities, row scope and bounded read-only execution.

## A live connector in Sources

Use Sources as the entry point for PostgreSQL, alongside the document connectors.
Present each permitted connection in the source grid with a live query action.
Only show the logical aliases and views from the caller's current authorized
database catalog. Opening a source selects that connection in the query editor
after a fresh access check. If access has changed, clear the selection and
withhold earlier results. The editor links back to Sources. Preserve existing
query and admin deep links, and remove the standalone Databases navigation item.

Admins can register, validate, curate, pause and disable PostgreSQL connections
from Sources. Reuse the same management UI for existing admin entry points.
Only a current admin can manage a connection. A member without a grant sees no
private connection metadata. Keep document connectors functional while database
metadata loads or fails. Clear state on principal changes.

This connector runs live read-only queries under ADR-0037. It has no sync job,
indexed document count or document deletion action. Keep operator credentials
and grants in the governed catalog. Use the existing authorized query APIs
and admin endpoints. Never copy connection details into document sync settings,
URLs or client storage.

## Register and check a connection

In Sources, choose Add source and select PostgreSQL. Choose an operator-approved connection policy,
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
without executing source SQL or exposing rows. Store the parsed logical query
and placeholder types after successful verification. Normalize placeholder
names in first-use order and retain references to repeated placeholders. Keep
the original statement, physical SQL, submitted bind names and values out of storage.
Return only the example ID, question, verification time and verified or stale
status. Verification is bound to the curated view revision, operator policy
generation and schema fingerprint. A policy generation change keeps old
examples stale after revalidation even if the fingerprint is unchanged.
Examples stay admin-only. Each view can retain up to 32 examples.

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

## Operator runbook

1. Start with an isolated application database at the current migration head
   and a disposable PostgreSQL source with a dedicated read-only login. Use
   separate credentials and the intended CA and hostname. Limit the login to
   the approved security-barrier views and remove write, ownership, temporary
   object and inherited administrative privileges. Match the source identity
   and tenant guards in [ADR-0037](../architecture/0037-governed-query-boundary.md).
2. In an interactive terminal with the application's operator environment, use
   the vault procedure below to create a dedicated `postgres_read` credential.
   Keep the credential in the vault. Supply the returned opaque reference to
   the policy and to the tenant administrator. An operator may provision a
   replacement under a fresh vault name to avoid affecting another source.
3. Set `DATABASE_CATALOG_POLICIES` in the operator-controlled application
   configuration. It is a JSON array and defaults to empty. Each entry takes
   `policy_alias`, `label`, `tenant_id`, `generation`, `host`, `port`, `database`,
   `role`, `secret_ref`, optional absolute `ca_file`, `pinned_ip`,
   `allow_networks`, `deny_networks`, `source_principals` and `views`. The
   address allowlist must include the exact pin and all allowed DNS answers.
   Cover every deployment infrastructure range in the deny inventory. Keep
   `allow_private` and `activate_queries` false for initial registration and
   review. A dedicated pinned endpoint is required for reliable cancellation
   and connection recovery proofs.
4. For each approved view, supply its logical `alias`, private `schema` and
   `relation`, private `tenant_column` and `principal_column`, stable `page_key`
   and a list of allowed `columns`. Use the [direct PostgreSQL
   configuration](0043-direct-postgres-query.md) for column kinds and
   capabilities. Map approved Lumen user UUIDs to native source principals in
   `source_principals`. Increment `generation` when the endpoint, credential
   binding or approved view definitions change. Treat network settings, CA,
   native identity mappings and physical columns as deployment-private.
5. In Lumen, register and validate. Confirm a member with no effective grant
   cannot discover the source. Record operator approval of the separate
   deployment gates before enabling `activate_queries`. Confirm the query
   governor admits the intended source and readers and denies revoked readers.
   Use the scoped disposable TLS and application database tests for rehearsal.
   The production network guard rejects loopback independently of tenant
   configuration. The integration test supplies an explicitly isolated
   loopback fixture at its test-only seam.
6. To roll back an activation, disable the source in Admin and remove its
   activation from the operator policy. Apply that configuration across
   replicas. Check that discovery, direct requests and continuation are
   denied. Revoke the dedicated source login and retire its sessions with
   the source DBA. Delete the vault credential after confirming it is
   dedicated to the retiring policy. Keep the encrypted application backup and
   audit history according to the existing retention policy. For a disposable
   fixture, tear down the source, application database and test CA. A database
   schema rollback is destructive to administrative catalog records. Use the
   ordinary backup, migration and restore procedure if one is required.

### Vault provisioning and revocation

Save the following code as a temporary `database_catalog_vault.py` in the
`backend` working directory and run `uv run python database_catalog_vault.py`.
The environment must use the same application database and encryption key as
the intended isolated deployment. Enter its tenant UUID and your current
tenant admin UUID as credential owner. Enter the new password at the
masked prompt in an interactive terminal. It is kept out of command arguments,
environment variables, shell history and input files. For revocation, choose
`revoke` and enter the exact retired reference. Remove the temporary script
after the operation.

```python
import asyncio
import warnings
from getpass import GetPassWarning, getpass
from uuid import UUID, uuid4

from app.core.config import get_settings
from app.db.repositories import AuditEventRepository, SecretRepository, UserRepository
from app.db.session import dispose_engine, tenant_session_scope
from app.domain.entities import Role, SecretKind
from app.services.audit import AuditSink
from app.services.secrets_service import build_secrets_service


async def main():
    action = input("Action (create/revoke): ").strip()
    if action not in {"create", "revoke"}:
        raise SystemExit("Choose create or revoke.")
    tenant = UUID(input("Tenant UUID: ").strip())
    admin_id = UUID(input("Your tenant admin UUID: ").strip())
    reference = None
    async with tenant_session_scope(tenant) as session:
        admin = await UserRepository(session, tenant).get(admin_id, refresh=True)
        if admin is None or Role.ADMIN not in admin.roles:
            raise SystemExit("The admin does not belong to this tenant.")
        vault = build_secrets_service(
            session,
            settings=get_settings(),
            tenant_id=tenant,
            owner_id=admin_id,
            roles=(Role.ADMIN,),
            audit=AuditSink(AuditEventRepository(session, tenant)),
            request_id=uuid4().hex,
            source_ip="127.0.0.1",
        )
        credentials = SecretRepository(session, tenant)
        if action == "create":
            name = input("Dedicated credential name: ").strip()
            if await credentials.get_by_owner_name(owner_id=admin_id, name=name):
                raise SystemExit("Choose a fresh credential name.")
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                password = getpass("Dedicated PostgreSQL password: ")
            try:
                saved = await vault.store_secret(
                    name=name,
                    kind=SecretKind.POSTGRES_READ,
                    plaintext=password,
                    include_hint=False,
                )
            finally:
                del password
            reference = saved.id
        else:
            identifier = UUID(input("Retired credential UUID: ").strip())
            row = await credentials.get(identifier)
            if row is None or row.owner_id != admin_id or row.kind != SecretKind.POSTGRES_READ:
                raise SystemExit("Credential unavailable for this tenant and owner.")
            await vault.delete_secret(identifier)
    if reference is not None:
        print(f"Credential reference: {reference}")
    else:
        print("Credential revoked.")


async def run():
    try:
        await main()
    except Exception:
        raise SystemExit("The vault operation failed. Check config and audit.") from None
    finally:
        await dispose_engine()


asyncio.run(run())
```
