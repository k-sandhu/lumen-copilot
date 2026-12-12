"""Pure, fail-closed Confluence Cloud ACL mapper (ADR-0019 §2, Issue #1127).

Confluence Cloud grants content read access only when **both** hold:

1. **Space read permission** — the principal holds a content-read permission on
   the enclosing space (direct user read or anonymous/public space read); AND
2. **Page read restrictions (explicit + inherited from ancestors)** — every
   active read-restriction layer in the page's ancestry chain (from root
   ancestor down to the page itself) ALSO permits the principal.

Intersections are evaluated strictly from ``space_principals`` through each
active restriction layer in ``read_restrictions``:

* An **unrestricted** layer (empty user and group lists, no unknown restriction
  buckets, not flagged restricted) does not narrow the effective set.
* An **active** restriction layer (any user entry, any group entry, any unknown
  bucket, or ``restricted=True``) MUST be intersected with the current
  effective set — so a restricted child page **never** leaks via parent-space
  grants or anonymous space access (INV-2).
* A restriction layer whose entries are all unmappable (e.g., restricted only
  to an unexpanded group or an unattested user) evaluates to ``frozenset()``,
  and intersecting with it immediately denies everyone (fail closed).
* Missing ``space_permissions`` or missing ``read_restrictions`` (caller did
  not prove the page unrestricted) fails closed to ``frozenset()``.

Pure over the frozen :class:`~app.connectors.base.AclMappingContext`: no I/O,
no clock reads, no module state, never mutates inputs.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Content-read operations and targets at the Confluence space level. Anything
# outside these sets (administer, delete, comment-only, unknown future ops)
# denies the entry (fail closed).
SPACE_READ_OPERATIONS = frozenset({"read"})
SPACE_READ_TARGETS = frozenset({"space", "page"})

# Known sub-buckets under a Confluence restriction layer's ``restrictions``
# object. Any extra/unknown bucket marks the layer active and contributes no
# principals (fail closed).
_KNOWN_RESTRICTION_BUCKETS = frozenset({"user", "group"})


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when an entry carries a revoked, time-boxed, or metadata-only state.

    Tests **key presence** for ``expirationTime`` and ``view`` (ADR-0019 §2):
    v1 models neither time-boxed grants nor metadata-only views, so an explicit
    ``null`` or empty value is still an unmodelled state that denies.
    """
    if entry.get("deleted"):
        return True
    if "expirationTime" in entry:
        return True
    return "view" in entry


def _map_space_entry(entry: Mapping[str, object], ctx: AclMappingContext) -> str | None:
    """Map ONE normalized Confluence space permission entry, or ``None`` (deny)."""
    if _entry_disqualified(entry):
        return None
    operation = entry.get("operation")
    if not isinstance(operation, Mapping):
        return None
    op_key = operation.get("key")
    target = operation.get("targetType")
    if not isinstance(op_key, str) or op_key not in SPACE_READ_OPERATIONS:
        return None
    if not isinstance(target, str) or target not in SPACE_READ_TARGETS:
        return None

    subject = entry.get("subject")
    if not isinstance(subject, Mapping):
        return None
    if _entry_disqualified(subject):
        return None

    subject_type = subject.get("type")
    if subject_type == "user":
        email = subject.get("email")
        if not isinstance(email, str) or not email:
            return None
        return ctx.principal_for_email(email)
    if subject_type == "group":
        group_id = subject.get("id") or subject.get("externalId")
        group_email = subject.get("email")
        return ctx.principal_for_external_group(
            external_id=group_id if isinstance(group_id, str) and group_id else None,
            email=group_email if isinstance(group_email, str) and group_email else None,
        )
    if subject_type == "anonymous":
        # Public Confluence space: every tenant member can read unrestricted
        # pages at the source regardless of email domain (subset proof holds).
        return ctx.tenant_principal
    # domain (no verified binding yet) and any unknown subject type ⇒ deny.
    return None


def _intersect_principals(
    left: frozenset[str],
    right: frozenset[str],
    *,
    tenant_principal: str,
) -> frozenset[str]:
    """Intersect two principal sets where ``tenant_principal`` covers all tenant users."""
    if not left or not right:
        return frozenset()
    left_all = tenant_principal in left
    right_all = tenant_principal in right
    if left_all and right_all:
        return frozenset({tenant_principal})
    if left_all:
        return right
    if right_all:
        return left
    return left & right


def _evaluate_restriction_layer(
    layer: object, ctx: AclMappingContext
) -> tuple[bool, frozenset[str]]:
    """Evaluate ONE Confluence read-restriction layer.

    Returns ``(is_active, allowed_principals)``:
    * ``(False, frozenset())`` — layer is **provably unrestricted** (no-op).
    * ``(True, principals)`` — layer is an **active restriction** that MUST be
      intersected with the running effective set. A malformed layer returns
      ``(True, frozenset())`` so the caller fails closed.
    """
    if not isinstance(layer, Mapping):
        return True, frozenset()
    if layer.get("operation") != "read":
        return True, frozenset()

    restrictions = layer.get("restrictions")
    if not isinstance(restrictions, Mapping):
        return True, frozenset()

    # Truncated / incomplete restriction payload from the provider ⇒ fail closed.
    if layer.get("incomplete") is True:
        return True, frozenset()

    user_bucket = restrictions.get("user")
    group_bucket = restrictions.get("group")

    if user_bucket is not None and not isinstance(user_bucket, Mapping):
        return True, frozenset()
    if group_bucket is not None and not isinstance(group_bucket, Mapping):
        return True, frozenset()

    user_results = user_bucket.get("results") if isinstance(user_bucket, Mapping) else []
    group_results = group_bucket.get("results") if isinstance(group_bucket, Mapping) else []

    if not isinstance(user_results, list) or not isinstance(group_results, list):
        return True, frozenset()

    # Check if the provider indicates there are more entries than returned.
    for bucket, results in ((user_bucket, user_results), (group_bucket, group_results)):
        if isinstance(bucket, Mapping):
            declared_size = bucket.get("size")
            if isinstance(declared_size, int) and declared_size > len(results):
                return True, frozenset()

    unknown_buckets = set(restrictions.keys()) - _KNOWN_RESTRICTION_BUCKETS
    is_active = (
        layer.get("restricted") is True
        or bool(user_results)
        or bool(group_results)
        or bool(unknown_buckets)
    )
    if not is_active:
        return False, frozenset()

    principals: set[str] = set()
    for user in user_results:
        if not isinstance(user, Mapping):
            continue
        if _entry_disqualified(user):
            continue
        # Only explicit user entries (or entries without a conflicting type)
        # map; groups/domains/unknown types in the user list are ignored.
        user_type = user.get("type")
        if user_type is not None and user_type not in {"known", "user"}:
            continue
        email = user.get("email")
        if not isinstance(email, str) or not email:
            continue
        principal = ctx.principal_for_email(email)
        if principal is not None:
            principals.add(principal)

    for group in group_results:
        if not isinstance(group, Mapping):
            continue
        if _entry_disqualified(group):
            continue
        group_ext_id = group.get("id") or group.get("externalId")
        group_email = group.get("email")
        principal = ctx.principal_for_external_group(
            external_id=group_ext_id if isinstance(group_ext_id, str) and group_ext_id else None,
            email=group_email if isinstance(group_email, str) and group_email else None,
        )
        if principal is not None:
            principals.add(principal)

    return True, frozenset(principals)


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map Confluence space permissions + page/ancestor read restrictions → principals.

    Expected ``raw`` shape::

        {
            "space_permissions": [
                {
                    "subject": {"type": "user", "email": "alice@acme.test"},
                    "operation": {"key": "read", "targetType": "space"},
                },
                ...
            ],
            "read_restrictions": [
                {
                    "operation": "read",
                    "restrictions": {
                        "user": {"results": [{"email": "alice@acme.test"}]},
                        "group": {"results": []},
                    },
                },
                ...
            ],
        }

    Both ``space_permissions`` and ``read_restrictions`` MUST be present lists;
    omitting either fails closed to ``frozenset()``.
    """
    space_perms = raw.get("space_permissions")
    read_restrictions = raw.get("read_restrictions")
    if not isinstance(space_perms, list) or not isinstance(read_restrictions, list):
        return frozenset()

    space_principals: set[str] = set()
    for entry in space_perms:
        if not isinstance(entry, Mapping):
            continue
        principal = _map_space_entry(entry, ctx)
        if principal is not None:
            space_principals.add(principal)

    effective = frozenset(space_principals)
    if not effective:
        return frozenset()

    for layer in read_restrictions:
        active, allowed = _evaluate_restriction_layer(layer, ctx)
        if not active:
            continue
        effective = _intersect_principals(effective, allowed, tenant_principal=ctx.tenant_principal)
        if not effective:
            return frozenset()

    return effective


__all__ = ("SPACE_READ_OPERATIONS", "SPACE_READ_TARGETS", "map_acl")
