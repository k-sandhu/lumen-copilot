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
