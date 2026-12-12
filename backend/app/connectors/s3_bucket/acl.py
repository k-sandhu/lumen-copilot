"""Pure, fail-closed Cloud Object Storage ACL mapper (ADR-0019 §2, Issue #1161).

Maps bucket/prefix IAM policy grants and per-object metadata/tag allow-lists
into Lumen's mirrored principal vocabulary (``user:<uuid>`` / ``tenant``) under
exclusive ``acl_enforced`` semantics (INV-2):

* **Bucket/prefix policy grants** (``bucket_grants``) define who may read
  objects under the bucket or prefix.
* **Object-level allow-list grants** (``object_grants``) derived from object
  metadata headers (``x-amz-meta-lumen-acl-*``, ``x-goog-meta-lumen-acl-*``,
  ``x-ms-meta-lumen-acl-*``) or object tags (``lumen-acl-*``) either:
  - **narrow** the bucket/prefix policy via strict intersection when
    ``inherit_policy=True`` (the default); or
  - **replace** the bucket/prefix policy when ``inherit_policy=False``
    (direct-only inheritance reduction, equivalent to Drive's
    ``inheritedPermissionsDisabled``).
* **Fail-closed on every unknown, missing, or unmodelled state**:
  - missing ``bucket_grants`` or missing ``object_grants`` ⇒ ``frozenset()``;
  - ``acl_incomplete=True`` (e.g. failed tag/policy fetch or malformed
    directive) ⇒ ``frozenset()``;
  - ``effect`` present and not ``"allow"`` (e.g. ``"deny"``) ⇒ entry denied;
  - ``deleted`` / ``revoked`` truthy ⇒ entry denied;
  - any ``expirationTime`` / ``expires_at`` key present ⇒ entry denied (v1
    models no time-boxed grants);
  - any ``view`` key present ⇒ entry denied (metadata-only views never grant
    content read access);
  - ``action`` / ``role`` outside :data:`OBJECT_READ_ACTIONS` ⇒ entry denied;
  - ``group`` (unexpanded in v1), ``domain`` (unverified in v1), IAM roles/ARNs,
    and any unknown principal type ⇒ entry denied;
  - unattested user email ⇒ dropped via ``ctx.principal_for_email``.

Pure over the frozen :class:`~app.connectors.base.AclMappingContext`: no I/O,
no clock reads, no module state, never mutates inputs.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping

from app.connectors.base import AclMappingContext

# Content-read actions/roles across AWS S3, GCS, Cloudflare R2, MinIO, and
# Azure Blob Storage. Anything outside this allowlist (e.g. s3:ListBucket,
# s3:HeadObject, s3:PutObject, s3:DeleteObject, unknown future actions) fails
# closed.
OBJECT_READ_ACTIONS = frozenset(
    {
        "read",
        "reader",
        "owner",
        "get_object",
        "s3:GetObject",
        "storage.objects.get",
        "blob:read",
    }
)

# Split delimiter for comma/semicolon-separated principal lists in metadata/tags.
_LIST_SPLIT_RE = re.compile(r"[,;]")

# Canonical metadata/tag keys recognized for per-object ACL directives.
_USERS_KEYS = frozenset({"lumen-acl-users", "acl-users"})
_PUBLIC_KEYS = frozenset({"lumen-acl-public", "acl-public"})
_GROUPS_KEYS = frozenset({"lumen-acl-groups", "acl-groups"})
_DOMAINS_KEYS = frozenset({"lumen-acl-domains", "acl-domains"})
_INHERIT_KEYS = frozenset({"lumen-acl-inherit", "acl-inherit"})
_EXPIRY_KEYS = frozenset({"lumen-acl-expires", "acl-expires", "expirationtime", "expires_at"})
_VIEW_KEYS = frozenset({"lumen-acl-view", "acl-view"})
_REVOKED_KEYS = frozenset({"lumen-acl-revoked", "acl-revoked"})


def _entry_disqualified(entry: Mapping[str, object]) -> bool:
    """True when a grant entry carries a revoked, denied, time-boxed, or
    metadata-only state (ADR-0019 §2).

    Tests **key presence** for ``expirationTime``, ``expires_at``, and ``view``:
    v1 models neither time-boxed grants nor metadata-only views, so even a
    ``null`` or empty value is an unmodelled state that denies.
    """
    effect = entry.get("effect")
    if effect is not None and effect != "allow":
        return True
    if entry.get("deleted") or entry.get("revoked"):
        return True
    if "expirationTime" in entry or "expires_at" in entry:
        return True
    return "view" in entry


def _map_grant_entry(entry: Mapping[str, object], ctx: AclMappingContext) -> str | None:
    """Map ONE normalized object-storage ACL grant entry, or ``None`` (deny)."""
    if _entry_disqualified(entry):
        return None

    action = entry.get("action")
    if action is None:
        action = entry.get("role")
    if not isinstance(action, str) or action not in OBJECT_READ_ACTIONS:
        return None

    principal_type = entry.get("type")
    if principal_type == "user":
        email = entry.get("email")
        if not isinstance(email, str) or not email.strip():
            return None
        return ctx.principal_for_email(email.strip())

    if principal_type in {"public", "anyone"}:
        # Publicly readable object/bucket: every tenant member can read it at
        # the source regardless of email domain (subset proof holds, §2).
        return ctx.tenant_principal

    # group (unexpanded in v1), domain (no verified binding in v1), iam_role,
    # service_account, and any unknown principal type ⇒ fail closed.
    return None


def _evaluate_grants(entries: list[object], ctx: AclMappingContext) -> frozenset[str]:
    """Evaluate a list of grant entries into normalized Lumen principals."""
    principals: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        principal = _map_grant_entry(entry, ctx)
        if principal is not None:
            principals.add(principal)
    return frozenset(principals)


def _intersect_principals(
    left: frozenset[str],
    right: frozenset[str],
    *,
    tenant_principal: str,
) -> frozenset[str]:
    """Intersect two principal sets where ``tenant_principal`` covers all users."""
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


def map_acl(raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
    """Map bucket/prefix policy grants + object-level allow-list → principals.

    Expected ``raw`` shape::

        {
            "bucket_grants": [
                {"type": "user", "action": "s3:GetObject", "email": "alice@acme.test"},
                ...
            ],
            "object_grants": [
                {"type": "user", "action": "s3:GetObject", "email": "alice@acme.test"},
                ...
            ],
            "inherit_policy": True,  # optional bool; False = direct object_grants only
        }

    Both ``bucket_grants`` and ``object_grants`` MUST be present lists;
    omitting either fails closed to ``frozenset()``.
    """
    if raw.get("acl_incomplete") is True:
        return frozenset()

    bucket_grants = raw.get("bucket_grants")
    object_grants = raw.get("object_grants")
    if not isinstance(bucket_grants, list) or not isinstance(object_grants, list):
        return frozenset()

    inherit_raw = raw.get("inherit_policy", True)
    if not isinstance(inherit_raw, bool):
        return frozenset()

    object_restricted = raw.get("object_restricted", False)
    if not isinstance(object_restricted, bool):
        return frozenset()

    if not inherit_raw:
        # Inheritance reduction (direct-only mode): bucket/prefix policy grants
        # are ignored; only explicit direct object grants admit.
        return _evaluate_grants(object_grants, ctx)

    bucket_principals = _evaluate_grants(bucket_grants, ctx)
    if not bucket_principals:
        return frozenset()

    if not object_grants and not object_restricted:
        return bucket_principals

    # Object specifies an explicit allow-list restriction: intersect with the
    # enclosing bucket/prefix grants so object-level tags/metadata can only
    # narrow access, never escalate past bucket policy (INV-2).
    object_principals = _evaluate_grants(object_grants, ctx)
    return _intersect_principals(
        bucket_principals,
        object_principals,
        tenant_principal=ctx.tenant_principal,
    )


def _split_csv(value: str) -> list[str]:
    return [part.strip() for part in _LIST_SPLIT_RE.split(value) if part.strip()]


def extract_object_acl_inputs(
    metadata: Mapping[str, str],
    tags: Mapping[str, str],
) -> dict[str, object]:
    """Normalize object metadata headers + object tags into ``map_acl`` inputs.

    Returns a dict with keys ``object_grants``, ``inherit_policy``,
    ``object_restricted``, and ``acl_incomplete`` ready to merge with
    ``bucket_grants``. Any unrecognized boolean directive or expiry/revoked/view
    marker fails closed cleanly.
    """
    merged: dict[str, str] = {}
    for source_map in (metadata, tags):
        for raw_key, raw_val in source_map.items():
            key = raw_key.strip().lower()
            merged[key] = raw_val.strip()

    inherit_policy = True
    acl_incomplete = False
    object_restricted = False
    grants: list[dict[str, object]] = []

    has_expiry = any(k in merged for k in _EXPIRY_KEYS)
    has_view = any(k in merged for k in _VIEW_KEYS)
    is_revoked = any(merged.get(k, "").lower() in {"true", "1", "yes"} for k in _REVOKED_KEYS)

    for key in _INHERIT_KEYS:
        if key in merged:
            val = merged[key].lower()
            if val == "false":
                inherit_policy = False
            elif val == "true":
                inherit_policy = True
            else:
                acl_incomplete = True

    for key in _USERS_KEYS:
        if key in merged:
            object_restricted = True
            for email in _split_csv(merged[key]):
                entry: dict[str, object] = {
                    "type": "user",
                    "action": "s3:GetObject",
                    "email": email,
                }
                if has_expiry:
                    entry["expirationTime"] = merged.get("lumen-acl-expires", "")
                if has_view:
                    entry["view"] = merged.get("lumen-acl-view", "metadata")
                if is_revoked:
                    entry["deleted"] = True
                grants.append(entry)

    for key in _PUBLIC_KEYS:
        if key in merged:
            object_restricted = True
            val = merged[key].lower()
            if val == "true":
                entry = {"type": "public", "action": "s3:GetObject"}
                if has_expiry:
                    entry["expirationTime"] = merged.get("lumen-acl-expires", "")
                if has_view:
                    entry["view"] = merged.get("lumen-acl-view", "metadata")
                if is_revoked:
                    entry["deleted"] = True
                grants.append(entry)
            elif val != "false":
                # Unknown directive value ⇒ fail closed.
                acl_incomplete = True

    for key in _GROUPS_KEYS:
        if key in merged:
            object_restricted = True
            for group_name in _split_csv(merged[key]):
                grants.append(
                    {
                        "type": "group",
                        "action": "s3:GetObject",
                        "group": group_name,
                    }
                )

    for key in _DOMAINS_KEYS:
        if key in merged:
            object_restricted = True
            for domain in _split_csv(merged[key]):
                grants.append(
                    {
                        "type": "domain",
                        "action": "s3:GetObject",
                        "domain": domain,
                    }
                )

    # An object carrying an expiry, view, or revoked flag without explicit user
    # entries still fails closed so inherited grants cannot bypass it.
    if (has_expiry or has_view or is_revoked) and not grants:
        object_restricted = True

    return {
        "object_grants": grants,
        "inherit_policy": inherit_policy,
        "object_restricted": object_restricted,
        "acl_incomplete": acl_incomplete,
    }


def parse_policy_manifest(raw_bytes: bytes) -> list[dict[str, object]] | None:
    """Parse a prefix ``.lumen-acl.json`` manifest into grant entries, or ``None``.

    Returns ``None`` on malformed JSON or unexpected schema so the caller fails
    closed (never treats a corrupted policy file as permissive).
    """
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(parsed, Mapping):
        return None
    raw_grants = parsed.get("grants")
    if not isinstance(raw_grants, list):
        return None
    grants: list[dict[str, object]] = []
    for item in raw_grants:
        if not isinstance(item, Mapping):
            return None
        grants.append({str(k): v for k, v in item.items()})
    return grants


__all__ = (
    "OBJECT_READ_ACTIONS",
    "extract_object_acl_inputs",
    "map_acl",
    "parse_policy_manifest",
)
