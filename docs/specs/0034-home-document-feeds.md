# Spec 0034 — Home document feeds

The [contract issue #987](https://github.com/k-sandhu/lumen-copilot/issues/987)
prepares [Home #976](https://github.com/k-sandhu/lumen-copilot/issues/976).
The December 11 decision includes every ready file the caller can open exactly
once, including directly shared files. The separate chat list continues to use
`GET /chat/sessions`. This change leaves the existing document list intact.

## Membership and pagination

`GET /home/documents` requires a bearer token and a feed. Apply tenant isolation,
ready status and the current document permission predicate from
[spec 0004](0004-security-and-domain-invariants.md) before pagination. Resolve
group membership again on each request. An enforced connector ACL is exclusive.
Neither ownership nor a grant overrides a stale or denied mirror.

- `uploads` contains the caller's own direct uploads, identified by owner and
  absent source ID under [ADR-0009](../architecture/0009-connector-framework-and-web-source.md).
- `additions` contains the rest of the permitted ready documents, including
  files shared directly or through a group and eligible connector content.
  Do not require visibility of a parent to display a permitted file.

Return the first eight results by default, with a limit of 1–20. Sort by original
creation time descending, then document UUID descending. This is the time the
file entered Lumen. A new grant does not change that time. Read up to one extra
eligible row to determine whether another page exists. The opaque continuation
binds the caller, tenant, feed and last returned sort key. Verify integrity
before using a cursor. Reject tampered values without identifying the invalid
field. Tokens must contain 1–512 characters. A removed boundary
row must not prevent the next read. Return 422 for malformed or mismatched
cursors and 401 for missing or expired credentials.

## Account layout

Home opens in **Ask and resume** for a new user. Users can switch to
**Start a task** or **Team workspace**. All three layouts use the same feeds,
permissions and deep links. Switching layouts never shares content.

The December 11 account-sync decision extends the
[account preference contract](0005-user-preferences-saved-searches-and-suggestions.md).
`GET /preferences` returns the effective `home_layout` as `ask_resume`,
`start_task` or `team_workspace`. A fresh read requires no write. Clients
during rollout treat an absent field as `ask_resume`. A layout change sends
only `home_layout` to `PATCH /preferences`. Omission leaves the stored layout
untouched, null clears it, and other strings return 422. Read the saved choice
on another device under the same principal. Never carry it across accounts.
If saving fails, surface the failure and restore the last confirmed choice.
Storage is tracked in [#995](https://github.com/k-sandhu/lumen-copilot/issues/995).

## Disclosure and verification

Expose only the document ID, filename and creation time, plus a nullable
continuation. Responses use `Cache-Control: private, no-store`. Never disclose
parent names, totals, snippets, pending files or hidden items in continuations.
Revalidate direct reads using the existing document endpoint and return 404
after revocation. Clear client state on principal change. Record the retrieval
through the existing audit sink without names, contents or cursors.

The contract tests pin shape, authentication, errors and disclosure limits.
For #976, verify a mixed fixture with personal uploads, a mirrored file owned
by the connector administrator, a direct share, a group share and inaccessible
items. Test tied timestamps, revocation between pages, empty results, principal
switching and teardown. A contract-only pass cannot prove runtime enforcement.

## Server implementation

Build each page with the shared permission predicate and select only the three
fields the feed exposes. Apply the feed partition and keyset comparison within
the same query before the one-row lookahead. Resolve group membership for
each request and bind the authenticated tenant for the database row policy.
The query does not look up the cursor boundary row.

Encode the last returned timestamp and document UUID in a versioned,
URL-safe cursor. Authenticate the payload and its caller, tenant and feed
with a purpose-specific HMAC key derived from the configured JWT secret.
Use constant-time signature verification. A malformed or mismatched cursor
receives the same validation error. Rotating the secret invalidates open
continuations, which can be restarted from the first page.

Record the feed name and returned item count using the existing retrieval
audit action before responding. The preference API resolves an absent or
cleared stored layout to Ask and resume and preserves fields omitted from a
partial update.
