"""Pure, fail-closed Box effective-read ACL mapper (Issue #1155, ADR-0019 §2).

Box grants content read access to an active item to its owner (``owned_by``)
plus active collaborators (direct file collaborations and waterfall-inherited
folder collaborations) holding a content-read role.

Fail-closed rules (INV-2, ADR-0019 §2):

* **Item status:** if ``item_status`` is present and not ``"active"`` (e.g.
  ``"trashed"`` or ``"deleted"``), deny all (``frozenset()``).
* **Missing collaboration list:** ``collaborations`` MUST be a ``list``; an
  absent or malformed ``collaborations`` field means the caller did not prove
  the item's ACL and fails closed to ``frozenset()``.
* **Shared links ALWAYS fail closed in v1:** Box ``shared_link`` objects
  (``access="open"``, ``"company"``, ``"collaborators"``, password-protected,
  or expiring) **never** widen the mirrored principal set — an open or company
  shared link cannot silently expose an item to the whole Lumen tenant.
* **Owner mapping:** ``owner`` (Box ``owned_by``) maps to ``user:<uuid>`` iff
  it is a live user entry with an attested ``login``/``email`` in ``ctx`` (not
  deleted, not inactive, no expiry/view disqualifier, and not filtered out by
  direct-only reduction).
* **Collaborator mapping:** each collaboration entry is admitted only when
  **all** hold:
  - not ``deleted`` / ``revoked``;
  - ``status`` absent or equal to ``"accepted"`` (``pending``/``rejected`` deny);
  - **no ``expires_at`` and no ``expirationTime`` key present** (key presence,
    not truthiness — v1 models no time-boxed shares);
  - **no ``view`` key present** (metadata-only views never grant content read);
  - ``role`` ∈ :data:`CONTENT_READ_ROLES` (``uploader`` is upload-only and
    denies; any unknown role denies);
  - when ``inherited_permissions_disabled=True``, only entries explicitly marked
    ``inherited is False`` are admitted (inherited or unlabelled entries deny);
  - principal type maps:
    * ``user`` → ``user:<uuid>`` iff ``login``/``email`` matches an **attested**
      tenant user and ``status`` (if present) is ``"active"``;
    * ``anyone`` (explicit unguarded public grant) → ``ctx.tenant_principal``;
    * ``group`` (unexpanded in v1), ``domain`` / ``company`` / ``enterprise``
      (no verified domain binding in v1), and any unknown type ⇒ deny.
* **Optional allow-list restriction:** when ``allowed_principals`` /
  ``allow_list`` is present (e.g. Box enterprise classification/shield scope
  narrowing), the effective principal set is strictly intersected with that
  allow-list (malformed or unmappable allow-list fails closed to ``frozenset()``).

Pure over the frozen :class:`~app.connectors.base.AclMappingContext`: no I/O,
no clock reads, no module state, never mutates inputs.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Box collaboration roles that grant content read/preview access.
# Deliberately excludes ``uploader`` (upload-only, cannot read/view files) and
# any unknown future roles (fail closed).
CONTENT_READ_ROLES = frozenset(
    {
        "owner",
        "co-owner",
        "editor",
        "viewer",
        "viewer uploader",
        "previewer",
        "previewer uploader",
    }
)


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when an entry carries a revoked, time-boxed, or metadata-only state.

    Tests **key presence** for ``expires_at``, ``expirationTime``, and ``view``
    (ADR-0019 §2): an unmodelled field state always fails closed.
    """
    if entry.get("deleted") or entry.get("revoked"):
        return True
    if "expires_at" in entry or "expirationTime" in entry:
        return True
    return "view" in entry


def _extract_email(subject: Mapping[str, object]) -> str | None:
    """Extract a Box user's email from ``login`` or ``email``."""
    for key in ("login", "email"):
        value = subject.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _is_direct(entry: Mapping[str, object]) -> bool:
    """True iff an entry provably marks itself direct (``inherited is False``)."""
    return entry.get("inherited") is False


def _map_subject(subject: Mapping[str, object], ctx: AclMappingContext) -> str | None:
    """Map ONE Box principal subject (``owned_by`` or ``accessible_by``) → principal."""
    if _entry_disqualified(subject):
        return None
    user_status = subject.get("status")
    if user_status is not None and user_status != "active":
        return None

    subject_type = subject.get("type")
    if subject_type == "user":
        email = _extract_email(subject)
        if email is None:
            return None
        return ctx.principal_for_email(email)
    if subject_type == "anyone":
        return ctx.tenant_principal
    # group (unexpanded in v1), domain/company/enterprise (no verified domain
    # binding in v1), and any unknown/future type ⇒ deny.
    return None


def _map_owner(
    owner: object,
    ctx: AclMappingContext,
    *,
    reduce_to_direct: bool,
) -> str | None:
    """Map the item's ``owner`` (Box ``owned_by``) if live and attested."""
    if not isinstance(owner, Mapping):
        return None
    if reduce_to_direct and owner.get("inherited") is True:
        return None
    if owner.get("type") not in {None, "user"}:
        return None
    if _entry_disqualified(owner):
        return None
    user_status = owner.get("status")
    if user_status is not None and user_status != "active":
        return None
    email = _extract_email(owner)
    if email is None:
        return None
    return ctx.principal_for_email(email)


def _map_collaboration(
    entry: Mapping[str, object],
    ctx: AclMappingContext,
    *,
    reduce_to_direct: bool,
) -> str | None:
    """Map ONE Box collaboration entry to a Lumen principal, or ``None`` (deny)."""
    if reduce_to_direct and not _is_direct(entry):
        return None
    if _entry_disqualified(entry):
        return None

    status = entry.get("status")
    if status is not None and status != "accepted":
        return None

    role = entry.get("role")
    if not isinstance(role, str) or role not in CONTENT_READ_ROLES:
        return None

    accessible_by = entry.get("accessible_by")
    if isinstance(accessible_by, Mapping):
        return _map_subject(accessible_by, ctx)
    if accessible_by is not None:
        # Malformed accessible_by ⇒ fail closed.
        return None

    # Allow flat subject fields (e.g. ``{"type": "anyone", "role": "viewer"}``)
    # when ``accessible_by`` is absent.
    return _map_subject(entry, ctx)


def _intersect_principals(
    left: frozenset[str],
    right: frozenset[str],
    *,
    tenant_principal: str,
) -> frozenset[str]:
    """Intersect two principal sets where ``tenant_principal`` covers tenant users."""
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


def _evaluate_allow_list(
    raw_allow_list: object,
    ctx: AclMappingContext,
) -> frozenset[str]:
    """Evaluate an explicit narrowing allow-list of subjects (fail closed)."""
    if not isinstance(raw_allow_list, list):
        return frozenset()
    allowed: set[str] = set()
    for item in raw_allow_list:
        if not isinstance(item, Mapping):
            continue
        principal = _map_subject(item, ctx)
        if principal is not None:
            allowed.add(principal)
    return frozenset(allowed)


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map a Box item's owner + collaborations → Lumen principal set (fail closed).

    Expected ``raw`` shape::

        {
            "item_status": "active",               # optional; non-"active" => deny all
            "owner": {"type": "user", "login": "alice@acme.test"},  # optional
            "collaborations": [                    # required list; absent => deny all
                {
                    "role": "viewer",
                    "status": "accepted",
                    "accessible_by": {"type": "user", "login": "bob@acme.test"},
                    "inherited": False,
                },
                ...
            ],
            "shared_link": {...} | None,           # ALWAYS fails closed in v1
            "inherited_permissions_disabled": bool,# optional; True => direct only
            "allow_list": [...],                   # optional narrowing intersection
        }

    ``shared_link`` (including ``access="open"`` and ``access="company"``) never
    grants access in v1 per INV-2. Unexpanded ``group`` collaborators and
    unattested emails map to nothing.
    """
    item_status = raw.get("item_status")
    if item_status is not None and item_status != "active":
        return frozenset()

    collaborations = raw.get("collaborations")
    if not isinstance(collaborations, list):
        return frozenset()

    reduce_to_direct = raw.get("inherited_permissions_disabled") is True
    principals: set[str] = set()

    owner_principal = _map_owner(raw.get("owner"), ctx, reduce_to_direct=reduce_to_direct)
    if owner_principal is not None:
        principals.add(owner_principal)

    for entry in collaborations:
        if not isinstance(entry, Mapping):
            continue
        principal = _map_collaboration(entry, ctx, reduce_to_direct=reduce_to_direct)
        if principal is not None:
            principals.add(principal)

    effective = frozenset(principals)
    if not effective:
        return frozenset()

    # Optional explicit narrowing allow-list (intersection).
    if "allow_list" in raw and raw["allow_list"] is not None:
        allow_principals = _evaluate_allow_list(raw["allow_list"], ctx)
        effective = _intersect_principals(
            effective, allow_principals, tenant_principal=ctx.tenant_principal
        )

    return effective


__all__ = ("CONTENT_READ_ROLES", "map_acl")
