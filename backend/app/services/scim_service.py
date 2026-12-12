"""SCIM 2.0 provisioning and admin bearer-token management services (ADR-0043 §6).

Two services live here, cleanly split by authentication boundary:

* :class:`ScimTokenService` — admin-only (``Role.ADMIN``, INV-5) lifecycle over
  per-tenant SCIM 2.0 bearer tokens (``/api/v1/admin/scim-tokens``). Token
  minting/hashing delegates exclusively to ``app.auth.scim_auth`` (ADR-0004).
  Cross-tenant token IDs return 404 (INV-1) with durable ``permission.denied``
  recording through :class:`PermissionDeniedContext`. Every create/revoke emits
  an audit event (INV-6) carrying only the non-secret ``token_prefix`` — never
  the raw token or its hash.
* :class:`ScimService` — RFC 7643/7644 Users & Groups provisioning authenticated
  by a tenant-bound :class:`ScimPrincipal`. Deactivating or deleting a user
  immediately revokes all active refresh tokens, bumps ``token_version`` (so
  existing access JWTs fail closed on the next request), removes all group
  memberships, and emits both ``scim.user_deprovisioned`` and
  ``auth.session_revoked`` (INV-4/INV-2/INV-6). Synced groups carry
  ``kind='external'`` + ``external_id``/``external_email`` to expand mirrored
  connector ACLs through the single ``retrieval/`` INV-2 chokepoint.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.scim_auth import (
    MAX_ACTIVE_SCIM_TOKENS_PER_TENANT,
    ScimPrincipal,
    generate_scim_token,
)
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from app.db.repositories import (
    SYSTEM_GROUP_NAME,
    GroupRepository,
    RefreshTokenRepository,
    ScimTokenRepository,
    UserRepository,
)
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import (
    AuditOutcome,
    AuthSource,
    EmailAttestationSource,
    Group,
    GroupKind,
    Role,
    ScimToken,
    User,
)
from app.services.audit import AuditSink, PermissionDeniedContext, audited_resource
from app.services.groups_service import MAX_GROUP_NAME_LENGTH

MAX_SCIM_TOKEN_NAME_LENGTH = 120
MAX_DISPLAY_NAME_LENGTH = 200
MAX_SCIM_PAGE_SIZE = 200

# RFC 7644 simple equality filter: `<attr> eq "<value>"` (case-insensitive op).
_SIMPLE_FILTER_RE = re.compile(
    r'^\s*([A-Za-z][A-Za-z0-9_.\-]*)\s+eq\s+"((?:\\.|[^"\\])*)"\s*$',
    re.IGNORECASE,
)
# RFC 7644 member removal path filter: `members[value eq "<uuid>"]` (Entra ID / Okta).
_MEMBER_FILTER_PATH_RE = re.compile(
    r'^\s*members\s*\[\s*value\s+eq\s+"([^"]+)"\s*\]\s*$',
    re.IGNORECASE,
)


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _unescape_scim_string(raw: str) -> str:
    return raw.replace('\\"', '"').replace("\\\\", "\\")


def _parse_scim_filter(
    filter_expr: str | None, *, allowed_attrs: Mapping[str, str]
) -> tuple[str | None, str | None]:
    """Parse an RFC 7644 simple ``<attr> eq "<value>"`` filter expression.

    Returns ``(canonical_key, value)`` or ``(None, None)`` when no filter was
    supplied. Raises :class:`ValidationError` (``code="invalidFilter"``) for
    malformed or unsupported filter expressions (fail closed, INV-8).
    """
    if filter_expr is None or not filter_expr.strip():
        return None, None
    match = _SIMPLE_FILTER_RE.match(filter_expr)
    if match is None:
        raise ValidationError(
            "Unsupported or malformed SCIM filter expression.",
            code="invalidFilter",
        )
    attr_key = allowed_attrs.get(match.group(1).casefold())
    if attr_key is None:
        raise ValidationError(
            f"Unsupported SCIM filter attribute {match.group(1)!r}.",
            code="invalidFilter",
        )
    return attr_key, _unescape_scim_string(match.group(2))


def _coerce_bool(value: object, *, field: str) -> bool:
    """Coerce RFC 7644 booleans (including Entra ID's string ``"True"``/``"False"``)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    raise ValidationError(f"SCIM field {field!r} must be a boolean.", code="invalidValue")


def _clean_email(raw: str) -> str:
    cleaned = raw.strip().lower()
    if not cleaned or "@" not in cleaned or len(cleaned) > 320 or any(c.isspace() for c in cleaned):
        raise ValidationError("SCIM userName must be a valid email address.", code="invalidValue")
    local, _, domain = cleaned.partition("@")
    if not local or not domain:
        raise ValidationError("SCIM userName must be a valid email address.", code="invalidValue")
    return cleaned


def _clean_optional_str(raw: object, *, max_len: int, field: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValidationError(f"SCIM field {field!r} must be a string.", code="invalidValue")
    cleaned = raw.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        raise ValidationError(
            f"SCIM field {field!r} exceeds maximum length of {max_len}.",
            code="invalidValue",
        )
    return cleaned


def _extract_member_ids(value: object) -> list[UUID]:
    """Parse SCIM ``members`` value (list of ``{"value": "<uuid>"}`` or single dict)."""
    if value is None:
        return []
    items: Sequence[object]
    if isinstance(value, Mapping):
        items = [value]
    elif isinstance(value, list):
        items = value
    else:
        raise ValidationError("SCIM members value must be a list or object.", code="invalidValue")

    ids: list[UUID] = []
    seen: set[UUID] = set()
    for item in items:
        if isinstance(item, Mapping):
            raw_id = item.get("value")
        elif isinstance(item, str):
            raw_id = item
        else:
            raise ValidationError(
                "Each SCIM member must carry a string value.", code="invalidValue"
            )
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValidationError(
                "Each SCIM member must carry a non-empty value.", code="invalidValue"
            )
        try:
            uid = UUID(raw_id.strip())
        except ValueError as exc:
            raise ValidationError(
                f"Invalid SCIM member identifier {raw_id!r}.", code="invalidValue"
            ) from exc
        if uid not in seen:
            seen.add(uid)
            ids.append(uid)
    return ids


# ---------------------------------------------------------------------------
# Admin SCIM Bearer Token Management (INV-1 / INV-5 / INV-6)
# ---------------------------------------------------------------------------


class ScimTokenService:
    """Admin-only CRUD over per-tenant SCIM 2.0 bearer tokens (ADR-0043 §6)."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        actor_id: UUID,
        roles: tuple[Role, ...],
        audit: AuditSink,
        denials: PermissionDeniedContext,
        request_id: str,
        source_ip: str,
    ) -> None:
        self._session = session
        self._tokens = ScimTokenRepository(session, tenant_id)
        self._tenant_id = tenant_id
        self._actor_id = actor_id
        self._is_admin = Role.ADMIN in roles
        self._audit = audit
        self._denials = denials
        self._denials.assert_user(tenant_id, actor_id)
        self._request_id = request_id
        self._source_ip = source_ip

    async def _require_admin(
        self,
        *,
        attempted_action: str,
        resource_id: str = "collection",
    ) -> None:
        if not self._is_admin:
            await self._denials.emit(
                resource_type="scim_token",
                resource_id=resource_id,
                attempted_action=attempted_action,
                reason="missing_required_role",
                required_roles=(Role.ADMIN.value,),
            )
            raise ForbiddenError("SCIM token management requires the admin role.")

    async def _get_or_404(self, token_id: UUID, *, attempted_action: str) -> ScimToken:
        token = await self._tokens.get(token_id)
        if token is None:
            await self._denials.emit(
                resource_type="scim_token",
                resource_id=str(token_id),
                attempted_action=attempted_action,
                reason="not_visible",
            )
            raise NotFoundError("SCIM token not found.")
        return token

    async def list_tokens(self) -> list[ScimToken]:
        """List SCIM tokens for the caller's tenant (never exposes raw tokens or hashes)."""
        await self._require_admin(attempted_action="scim_token.list")
        return await self._tokens.list_all()

    async def create_token(
        self,
        *,
        name: str,
        expires_at: datetime | None = None,
    ) -> tuple[ScimToken, str]:
        """Mint a new SCIM bearer token; returns ``(record, one_time_raw_token)``."""
        await self._require_admin(attempted_action="scim_token.create", resource_id="new")
        cleaned_name = name.strip()
        if not cleaned_name or len(cleaned_name) > MAX_SCIM_TOKEN_NAME_LENGTH:
            raise ValidationError(
                f"SCIM token name must be 1..{MAX_SCIM_TOKEN_NAME_LENGTH} characters.",
                code="invalid_scim_token_name",
            )
        normalized_expires: datetime | None = None
        if expires_at is not None:
            normalized_expires = _as_utc(expires_at)
            if normalized_expires <= datetime.now(UTC):
                raise ValidationError(
                    "SCIM token expires_at must be in the future.",
                    code="invalid_scim_token_expiry",
                )
        active_count = await self._tokens.count_active()
        if active_count >= MAX_ACTIVE_SCIM_TOKENS_PER_TENANT:
            raise ConflictError(
                f"A tenant may hold at most {MAX_ACTIVE_SCIM_TOKENS_PER_TENANT} "
                "active SCIM tokens.",
                code="scim_token_limit_reached",
            )

        minted = generate_scim_token()
        record = await self._tokens.create(
            name=cleaned_name,
            token_prefix=minted.token_prefix,
            token_hash=minted.token_hash,
            expires_at=normalized_expires,
            created_by=self._actor_id,
        )
        metadata: dict[str, object] = {
            "name": record.name,
            "token_prefix": record.token_prefix,
        }
        if record.expires_at is not None:
            metadata["expires_at"] = _as_utc(record.expires_at).isoformat()
        await self._audit.emit(
            action=AuditAction.SCIM_TOKEN_CREATED,
            actor=AuditActor.user(self._actor_id),
            resource_type="scim_token",
            resource_id=str(record.id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata=metadata,
        )
        return record, minted.raw_token

    @audited_resource("scim_token.read", "scim_token", "token_id")
    async def get_token(self, token_id: UUID) -> ScimToken:
        """Read one SCIM token's metadata; foreign-tenant or absent → 404 (INV-1)."""
        await self._require_admin(attempted_action="scim_token.read", resource_id=str(token_id))
        return await self._get_or_404(token_id, attempted_action="scim_token.read")

    @audited_resource("scim_token.revoke", "scim_token", "token_id")
    async def revoke_token(self, token_id: UUID) -> ScimToken:
        """Immediately revoke a SCIM bearer token; foreign-tenant or absent → 404 (INV-1)."""
        await self._require_admin(attempted_action="scim_token.revoke", resource_id=str(token_id))
        existing = await self._get_or_404(token_id, attempted_action="scim_token.revoke")
        was_revoked = existing.revoked_at is not None
        revoked = await self._tokens.revoke(token_id, revoked_by=self._actor_id)
        if revoked is None:  # pragma: no cover — checked above
            raise NotFoundError("SCIM token not found.")
        if not was_revoked:
            await self._audit.emit(
                action=AuditAction.SCIM_TOKEN_REVOKED,
                actor=AuditActor.user(self._actor_id),
                resource_type="scim_token",
                resource_id=str(revoked.id),
                outcome=AuditOutcome.ALLOWED,
                request_id=self._request_id,
                source_ip=self._source_ip,
                metadata={
                    "name": revoked.name,
                    "token_prefix": revoked.token_prefix,
                },
            )
        return revoked


# ---------------------------------------------------------------------------
# SCIM 2.0 Provisioning Engine (RFC 7643 / RFC 7644, ADR-0043 §6)
# ---------------------------------------------------------------------------


class ScimService:
    """Tenant-scoped SCIM 2.0 Users & Groups provisioning (ADR-0043 §6)."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        scim_principal: ScimPrincipal,
        audit: AuditSink,
        request_id: str,
        source_ip: str,
    ) -> None:
        self._session = session
        self._principal = scim_principal
        self._tenant_id = scim_principal.tenant_id
        self._users = UserRepository(session, self._tenant_id)
        self._groups = GroupRepository(session, self._tenant_id)
        self._refresh_tokens = RefreshTokenRepository(session, self._tenant_id)
        self._audit = audit
        self._request_id = request_id
        self._source_ip = source_ip

    async def _emit(
        self,
        *,
        action: AuditAction,
        resource_type: str,
        resource_id: str,
        metadata: dict[str, object],
    ) -> None:
        safe_metadata: dict[str, object] = {
            "scim_token_id": str(self._principal.token_id),
            **{k: v for k, v in metadata.items() if v is not None},
        }
        await self._audit.emit(
            action=action,
            actor=AuditActor.system(),
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata=safe_metadata,
        )

    @staticmethod
    def _clean_group_name(name: str) -> str:
        cleaned = name.strip()
        if not cleaned or len(cleaned) > MAX_GROUP_NAME_LENGTH:
            raise ValidationError(
                f"SCIM group displayName must be 1..{MAX_GROUP_NAME_LENGTH} characters.",
                code="invalidValue",
            )
        if cleaned.casefold() == SYSTEM_GROUP_NAME.casefold():
            raise ConflictError(
                f"{SYSTEM_GROUP_NAME!r} is reserved for the tenant-wide group.",
                code="uniqueness",
            )
        return cleaned

    @staticmethod
    def _infer_external_email(*, external_email: str | None, external_id: str | None) -> str | None:
        if external_email is not None:
            cleaned = external_email.strip().lower()
            return cleaned if cleaned else None
        if (
            external_id is not None
            and "@" in external_id
            and not any(c.isspace() for c in external_id)
        ):
            return external_id.strip().lower()
        return None

    async def _deprovision_user(self, user: User) -> User:
        """Immediate offboarding in one tenant-bound transaction (ADR-0043 §6).

        1. Marks ``is_active=False``, sets ``deprovisioned_at=now()``, and
           increments ``token_version`` (invalidating pre-existing access JWTs).
        2. Deletes every ``group_members`` row for this user so group grants and
           mirrored external-group ACLs exclude them on the very next request.
        3. Bulk-revokes every active ``refresh_tokens`` row for this user.
        4. Emits both ``scim.user_deprovisioned`` and ``auth.session_revoked``.
        """
        updated = await self._users.update_scim_fields(
            user.id,
            is_active=False,
            bump_token_version=True,
        )
        if updated is None:  # pragma: no cover — caller verified existence
            raise NotFoundError("User not found.")
        removed_memberships = await self._groups.remove_user_from_all_groups(user.id)
        revoked_sessions = await self._refresh_tokens.revoke_all_for_user(user.id)

        await self._emit(
            action=AuditAction.SCIM_USER_DEPROVISIONED,
            resource_type="user",
            resource_id=str(updated.id),
            metadata={
                "active": False,
                "removed_group_memberships": removed_memberships,
                "revoked_refresh_tokens": revoked_sessions,
            },
        )
        await self._emit(
            action=AuditAction.AUTH_SESSION_REVOKED,
            resource_type="session",
            resource_id=str(updated.id),
            metadata={
                "reason": "scim_deprovisioned",
                "revoked_count": revoked_sessions,
            },
        )
        return updated

    # --- Users --------------------------------------------------------------

    async def list_users(
        self,
        *,
        filter_expr: str | None = None,
        start_index: int = 1,
        count: int = 100,
    ) -> tuple[list[User], int]:
        attr, value = _parse_scim_filter(
            filter_expr,
            allowed_attrs={
                "username": "email",
                "emails.value": "email",
                "externalid": "external_id",
            },
        )
        bounded_start = max(1, start_index)
        bounded_count = max(0, min(MAX_SCIM_PAGE_SIZE, count))
        return await self._users.list_for_scim(
            email_eq=value if attr == "email" else None,
            external_id_eq=value if attr == "external_id" else None,
            start_index=bounded_start,
            count=bounded_count,
        )

    async def get_user(self, user_id: UUID) -> User:
        user = await self._users.get(user_id)
        if user is None:
            raise NotFoundError("User not found.")
        return user

    async def create_user(
        self,
        *,
        user_name: str,
        external_id: str | None = None,
        display_name: str | None = None,
        active: bool = True,
    ) -> User:
        email = _clean_email(user_name)
        clean_ext = _clean_optional_str(external_id, max_len=512, field="externalId")
        clean_display = _clean_optional_str(
            display_name, max_len=MAX_DISPLAY_NAME_LENGTH, field="displayName"
        )

        if await self._users.get_by_email_casefold(email) is not None:
            raise ConflictError(
                f"A user with userName {email!r} already exists.",
                code="uniqueness",
            )
        if (
            clean_ext is not None
            and await self._users.get_by_scim_external_id(clean_ext) is not None
        ):
            raise ConflictError(
                f"A user with externalId {clean_ext!r} already exists.",
                code="uniqueness",
            )

        now = datetime.now(UTC)
        try:
            user = await self._users.create(
                email=email,
                password_hash=None,
                roles=(Role.MEMBER,),
                auth_source=AuthSource.SCIM,
                is_active=active,
                deprovisioned_at=None if active else now,
                scim_external_id=clean_ext,
                display_name=clean_display,
                email_attested_at=now,
                email_attestation_source=EmailAttestationSource.SCIM,
            )
        except IntegrityError as exc:
            raise ConflictError("User already exists in this tenant.", code="uniqueness") from exc

        await self._emit(
            action=AuditAction.SCIM_USER_PROVISIONED,
            resource_type="user",
            resource_id=str(user.id),
            metadata={
                "active": user.is_active,
                "external_id": user.scim_external_id,
            },
        )
        return user

    async def replace_user(
        self,
        user_id: UUID,
        *,
        user_name: str,
        external_id: str | None = None,
        display_name: str | None = None,
        active: bool = True,
    ) -> User:
        existing = await self._users.get(user_id)
        if existing is None:
            raise NotFoundError("User not found.")

        email = _clean_email(user_name)
        clean_ext = _clean_optional_str(external_id, max_len=512, field="externalId")
        clean_display = _clean_optional_str(
            display_name, max_len=MAX_DISPLAY_NAME_LENGTH, field="displayName"
        )

        email_owner = await self._users.get_by_email_casefold(email)
        if email_owner is not None and email_owner.id != user_id:
            raise ConflictError(
                f"A user with userName {email!r} already exists.",
                code="uniqueness",
            )
        if clean_ext is not None:
            ext_owner = await self._users.get_by_scim_external_id(clean_ext)
            if ext_owner is not None and ext_owner.id != user_id:
                raise ConflictError(
                    f"A user with externalId {clean_ext!r} already exists.",
                    code="uniqueness",
                )

        try:
            updated = await self._users.update_scim_fields(
                user_id,
                email=email,
                scim_external_id=clean_ext,
                display_name=clean_display,
                is_active=True if active else existing.is_active,
                attested_via_scim=True,
            )
        except IntegrityError as exc:
            raise ConflictError("Conflicting SCIM user attribute.", code="uniqueness") from exc
        if updated is None:  # pragma: no cover
            raise NotFoundError("User not found.")

        if not active:
            return await self._deprovision_user(updated)

        await self._emit(
            action=AuditAction.SCIM_USER_UPDATED,
            resource_type="user",
            resource_id=str(updated.id),
            metadata={"active": updated.is_active, "external_id": updated.scim_external_id},
        )
        return updated

    async def patch_user(
        self,
        user_id: UUID,
        *,
        operations: Sequence[Mapping[str, object]],
    ) -> User:
        existing = await self._users.get(user_id)
        if existing is None:
            raise NotFoundError("User not found.")
        if not operations:
            raise ValidationError(
                "SCIM PatchOp requires at least one operation.", code="invalidSyntax"
            )

        new_email = existing.email
        new_ext = existing.scim_external_id
        new_display = existing.display_name
        new_active = existing.is_active
        active_set_false = False

        for raw_op in operations:
            op_name = raw_op.get("op")
            if not isinstance(op_name, str) or op_name.strip().lower() not in {
                "add",
                "replace",
                "remove",
            }:
                raise ValidationError(
                    f"Unsupported SCIM PatchOp operation {op_name!r}.", code="invalidSyntax"
                )
            op = op_name.strip().lower()
            raw_path = raw_op.get("path")
            path = (
                raw_path.strip().lower() if isinstance(raw_path, str) and raw_path.strip() else None
            )
            value = raw_op.get("value")

            if path is None:
                if op == "remove" or not isinstance(value, Mapping):
                    raise ValidationError(
                        "Pathless SCIM PatchOp must provide an object value.",
                        code="invalidSyntax",
                    )
                for attr_k, attr_v in value.items():
                    key = str(attr_k).strip().lower()
                    if key == "active":
                        new_active = _coerce_bool(attr_v, field="active")
                        if not new_active:
                            active_set_false = True
                    elif key == "username":
                        if not isinstance(attr_v, str):
                            raise ValidationError("userName must be a string.", code="invalidValue")
                        new_email = _clean_email(attr_v)
                    elif key == "externalid":
                        new_ext = _clean_optional_str(attr_v, max_len=512, field="externalId")
                    elif key == "displayname":
                        new_display = _clean_optional_str(
                            attr_v, max_len=MAX_DISPLAY_NAME_LENGTH, field="displayName"
                        )
                    elif key == "name" and isinstance(attr_v, Mapping):
                        formatted = attr_v.get("formatted")
                        if isinstance(formatted, str) and formatted.strip():
                            new_display = _clean_optional_str(
                                formatted, max_len=MAX_DISPLAY_NAME_LENGTH, field="name.formatted"
                            )
                        else:
                            parts = [
                                str(attr_v.get(k, "")).strip()
                                for k in ("givenName", "familyName")
                                if isinstance(attr_v.get(k), str) and str(attr_v.get(k)).strip()
                            ]
                            if parts:
                                new_display = _clean_optional_str(
                                    " ".join(parts),
                                    max_len=MAX_DISPLAY_NAME_LENGTH,
                                    field="name",
                                )
                    elif key == "emails" and isinstance(attr_v, list):
                        for entry in attr_v:
                            if isinstance(entry, Mapping) and isinstance(entry.get("value"), str):
                                new_email = _clean_email(str(entry["value"]))
                                break
            elif path == "active":
                if op == "remove":
                    new_active = False
                    active_set_false = True
                else:
                    new_active = _coerce_bool(value, field="active")
                    if not new_active:
                        active_set_false = True
            elif path == "username" or path.startswith("emails"):
                if op == "remove":
                    raise ValidationError("userName cannot be removed.", code="mutability")
                if isinstance(value, str):
                    new_email = _clean_email(value)
                elif isinstance(value, list) and value and isinstance(value[0], Mapping):
                    raw_val = value[0].get("value")
                    if not isinstance(raw_val, str):
                        raise ValidationError("emails value must be a string.", code="invalidValue")
                    new_email = _clean_email(raw_val)
                else:
                    raise ValidationError("userName must be a string.", code="invalidValue")
            elif path == "externalid":
                new_ext = (
                    None
                    if op == "remove"
                    else _clean_optional_str(value, max_len=512, field="externalId")
                )
            elif path in {"displayname", "name.formatted"}:
                new_display = (
                    None
                    if op == "remove"
                    else _clean_optional_str(value, max_len=MAX_DISPLAY_NAME_LENGTH, field=path)
                )
            elif path == "name":
                if op == "remove":
                    new_display = None
                elif isinstance(value, Mapping):
                    formatted = value.get("formatted")
                    if isinstance(formatted, str) and formatted.strip():
                        new_display = _clean_optional_str(
                            formatted, max_len=MAX_DISPLAY_NAME_LENGTH, field="name.formatted"
                        )
                    else:
                        parts = [
                            str(value.get(k, "")).strip()
                            for k in ("givenName", "familyName")
                            if isinstance(value.get(k), str) and str(value.get(k)).strip()
                        ]
                        new_display = (
                            _clean_optional_str(
                                " ".join(parts), max_len=MAX_DISPLAY_NAME_LENGTH, field="name"
                            )
                            if parts
                            else None
                        )
            else:
                # Ignore unknown optional SCIM enterprise attributes gracefully per RFC 7644.
                continue

        if new_email != existing.email:
            email_owner = await self._users.get_by_email_casefold(new_email)
            if email_owner is not None and email_owner.id != user_id:
                raise ConflictError(
                    f"A user with userName {new_email!r} already exists.",
                    code="uniqueness",
                )
        if new_ext is not None and new_ext != existing.scim_external_id:
            ext_owner = await self._users.get_by_scim_external_id(new_ext)
            if ext_owner is not None and ext_owner.id != user_id:
                raise ConflictError(
                    f"A user with externalId {new_ext!r} already exists.",
                    code="uniqueness",
                )

        updated = await self._users.update_scim_fields(
            user_id,
            email=new_email,
            scim_external_id=new_ext,
            display_name=new_display,
            is_active=True if new_active else existing.is_active,
            attested_via_scim=True,
        )
        if updated is None:  # pragma: no cover
            raise NotFoundError("User not found.")

        if not new_active or active_set_false:
            return await self._deprovision_user(updated)

        await self._emit(
            action=AuditAction.SCIM_USER_UPDATED,
            resource_type="user",
            resource_id=str(updated.id),
            metadata={"active": updated.is_active, "external_id": updated.scim_external_id},
        )
        return updated

    async def delete_user(self, user_id: UUID) -> None:
        """SCIM DELETE performs immediate deactivation without dropping audit provenance."""
        existing = await self._users.get(user_id)
        if existing is None:
            raise NotFoundError("User not found.")
        await self._deprovision_user(existing)

    # --- Groups (kind='external', ADR-0043 §6) ------------------------------

    async def _get_external_group_or_404(self, group_id: UUID) -> Group:
        group = await self._groups.get(group_id)
        if group is None or not group.is_external:
            raise NotFoundError("Group not found.")
        return group

    async def _validate_tenant_members(self, member_ids: Sequence[UUID]) -> None:
        """Every member UUID MUST belong to this tenant (foreign tenant → 404, INV-1)."""
        for uid in member_ids:
            if await self._users.get(uid) is None:
                raise NotFoundError("User not found.")

    async def list_groups(
        self,
        *,
        filter_expr: str | None = None,
        start_index: int = 1,
        count: int = 100,
    ) -> tuple[list[tuple[Group, list[User]]], int]:
        attr, value = _parse_scim_filter(
            filter_expr,
            allowed_attrs={
                "displayname": "display_name",
                "externalid": "external_id",
            },
        )
        bounded_start = max(1, start_index)
        bounded_count = max(0, min(MAX_SCIM_PAGE_SIZE, count))
        groups, total = await self._groups.list_for_scim(
            display_name_eq=value if attr == "display_name" else None,
            external_id_eq=value if attr == "external_id" else None,
            start_index=bounded_start,
            count=bounded_count,
        )
        result: list[tuple[Group, list[User]]] = []
        for group in groups:
            members = await self._groups.list_members(group.id)
            result.append((group, members))
        return result, total

    async def get_group(self, group_id: UUID) -> tuple[Group, list[User]]:
        group = await self._get_external_group_or_404(group_id)
        members = await self._groups.list_members(group.id)
        return group, members

    async def create_group(
        self,
        *,
        display_name: str,
        external_id: str | None = None,
        external_email: str | None = None,
        member_ids: Sequence[UUID] = (),
    ) -> tuple[Group, list[User]]:
        cleaned_name = self._clean_group_name(display_name)
        clean_ext_id = _clean_optional_str(external_id, max_len=512, field="externalId")
        clean_ext_email = self._infer_external_email(
            external_email=_clean_optional_str(external_email, max_len=320, field="externalEmail"),
            external_id=clean_ext_id,
        )

        if await self._groups.get_by_name(cleaned_name) is not None:
            raise ConflictError(
                f"A group named {cleaned_name!r} already exists.", code="uniqueness"
            )
        if (
            clean_ext_id is not None
            and await self._groups.get_by_external_id(clean_ext_id) is not None
        ):
            raise ConflictError(
                f"A group with externalId {clean_ext_id!r} already exists.", code="uniqueness"
            )
        if (
            clean_ext_email is not None
            and await self._groups.get_by_external_email(clean_ext_email) is not None
        ):
            raise ConflictError(
                f"A group with externalEmail {clean_ext_email!r} already exists.",
                code="uniqueness",
            )

        await self._validate_tenant_members(member_ids)

        try:
            group = await self._groups.create(
                name=cleaned_name,
                created_by=None,
                kind=GroupKind.EXTERNAL,
                external_id=clean_ext_id,
                external_email=clean_ext_email,
                external_synced_at=datetime.now(UTC),
                sync_stale=False,
            )
        except IntegrityError as exc:
            raise ConflictError("Conflicting SCIM group attribute.", code="uniqueness") from exc

        added = 0
        for uid in member_ids:
            if await self._groups.add_member(group_id=group.id, user_id=uid, added_by=None):
                added += 1

        await self._emit(
            action=AuditAction.SCIM_GROUP_SYNCED,
            resource_type="group",
            resource_id=str(group.id),
            metadata={
                "display_name": group.name,
                "external_id": group.external_id,
                "added_count": added,
                "removed_count": 0,
            },
        )
        members = await self._groups.list_members(group.id)
        return group, members

    async def replace_group(
        self,
        group_id: UUID,
        *,
        display_name: str,
        external_id: str | None = None,
        external_email: str | None = None,
        member_ids: Sequence[UUID] = (),
    ) -> tuple[Group, list[User]]:
        existing = await self._get_external_group_or_404(group_id)
        cleaned_name = self._clean_group_name(display_name)
        clean_ext_id = _clean_optional_str(external_id, max_len=512, field="externalId")
        clean_ext_email = self._infer_external_email(
            external_email=_clean_optional_str(external_email, max_len=320, field="externalEmail"),
            external_id=clean_ext_id,
        )

        name_owner = await self._groups.get_by_name(cleaned_name)
        if name_owner is not None and name_owner.id != group_id:
            raise ConflictError(
                f"A group named {cleaned_name!r} already exists.", code="uniqueness"
            )
        if clean_ext_id is not None:
            ext_owner = await self._groups.get_by_external_id(clean_ext_id)
            if ext_owner is not None and ext_owner.id != group_id:
                raise ConflictError(
                    f"A group with externalId {clean_ext_id!r} already exists.", code="uniqueness"
                )
        if clean_ext_email is not None:
            email_owner = await self._groups.get_by_external_email(clean_ext_email)
            if email_owner is not None and email_owner.id != group_id:
                raise ConflictError(
                    f"A group with externalEmail {clean_ext_email!r} already exists.",
                    code="uniqueness",
                )

        desired = set(member_ids)
        current = set(await self._groups.list_member_ids(group_id))
        to_add = desired - current
        to_remove = current - desired

        await self._validate_tenant_members(list(to_add))

        updated = await self._groups.update_external_group(
            existing.id,
            name=cleaned_name,
            external_id=clean_ext_id,
            external_email=clean_ext_email,
            external_synced_at=datetime.now(UTC),
            sync_stale=False,
        )
        if updated is None:  # pragma: no cover
            raise NotFoundError("Group not found.")

        added = 0
        for uid in to_add:
            if await self._groups.add_member(group_id=group_id, user_id=uid, added_by=None):
                added += 1
        removed = 0
        for uid in to_remove:
            if await self._groups.remove_member(group_id=group_id, user_id=uid):
                removed += 1

        await self._emit(
            action=AuditAction.SCIM_GROUP_SYNCED,
            resource_type="group",
            resource_id=str(updated.id),
            metadata={
                "display_name": updated.name,
                "external_id": updated.external_id,
                "added_count": added,
                "removed_count": removed,
            },
        )
        members = await self._groups.list_members(group_id)
        return updated, members

    async def patch_group(
        self,
        group_id: UUID,
        *,
        operations: Sequence[Mapping[str, object]],
    ) -> tuple[Group, list[User]]:
        existing = await self._get_external_group_or_404(group_id)
        if not operations:
            raise ValidationError(
                "SCIM PatchOp requires at least one operation.", code="invalidSyntax"
            )

        new_name = existing.name
        new_ext_id = existing.external_id
        new_ext_email = existing.external_email
        current_members = set(await self._groups.list_member_ids(group_id))
        working_members = set(current_members)

        for raw_op in operations:
            op_name = raw_op.get("op")
            if not isinstance(op_name, str) or op_name.strip().lower() not in {
                "add",
                "replace",
                "remove",
            }:
                raise ValidationError(
                    f"Unsupported SCIM PatchOp operation {op_name!r}.", code="invalidSyntax"
                )
            op = op_name.strip().lower()
            raw_path = raw_op.get("path")
            path_raw_str = (
                raw_path.strip() if isinstance(raw_path, str) and raw_path.strip() else None
            )
            path = path_raw_str.lower() if path_raw_str is not None else None
            value = raw_op.get("value")

            if path is None:
                if op == "remove" or not isinstance(value, Mapping):
                    raise ValidationError(
                        "Pathless SCIM PatchOp must provide an object value.",
                        code="invalidSyntax",
                    )
                for attr_k, attr_v in value.items():
                    key = str(attr_k).strip().lower()
                    if key == "displayname":
                        if not isinstance(attr_v, str):
                            raise ValidationError(
                                "displayName must be a string.", code="invalidValue"
                            )
                        new_name = self._clean_group_name(attr_v)
                    elif key == "externalid":
                        new_ext_id = _clean_optional_str(attr_v, max_len=512, field="externalId")
                    elif key in {"externalemail", "mail"}:
                        new_ext_email = _clean_optional_str(
                            attr_v, max_len=320, field="externalEmail"
                        )
                    elif key == "members":
                        member_uuids = set(_extract_member_ids(attr_v))
                        if op == "add":
                            working_members |= member_uuids
                        else:
                            working_members = member_uuids
            elif path == "displayname":
                if op == "remove" or not isinstance(value, str):
                    raise ValidationError(
                        "displayName must be a non-empty string.", code="invalidValue"
                    )
                new_name = self._clean_group_name(value)
            elif path == "externalid":
                new_ext_id = (
                    None
                    if op == "remove"
                    else _clean_optional_str(value, max_len=512, field="externalId")
                )
            elif path in {"externalemail", "mail"}:
                new_ext_email = (
                    None
                    if op == "remove"
                    else _clean_optional_str(value, max_len=320, field="externalEmail")
                )
            elif path == "members":
                if op == "add":
                    working_members |= set(_extract_member_ids(value))
                elif op == "replace":
                    working_members = set(_extract_member_ids(value))
                elif op == "remove":
                    if value is None:
                        working_members.clear()
                    else:
                        working_members -= set(_extract_member_ids(value))
            elif path_raw_str is not None:
                member_match = _MEMBER_FILTER_PATH_RE.match(path_raw_str)
                if member_match is not None:
                    if op != "remove":
                        raise ValidationError(
                            "Member filter path is supported only for 'remove'.",
                            code="invalidSyntax",
                        )
                    try:
                        target_uid = UUID(member_match.group(1).strip())
                    except ValueError as exc:
                        raise ValidationError(
                            "Invalid member UUID in SCIM remove path.", code="invalidValue"
                        ) from exc
                    working_members.discard(target_uid)
                else:
                    continue

        if new_name != existing.name:
            name_owner = await self._groups.get_by_name(new_name)
            if name_owner is not None and name_owner.id != group_id:
                raise ConflictError(
                    f"A group named {new_name!r} already exists.", code="uniqueness"
                )
        if new_ext_id is not None and new_ext_id != existing.external_id:
            ext_owner = await self._groups.get_by_external_id(new_ext_id)
            if ext_owner is not None and ext_owner.id != group_id:
                raise ConflictError(
                    f"A group with externalId {new_ext_id!r} already exists.", code="uniqueness"
                )
        inferred_email = self._infer_external_email(
            external_email=new_ext_email, external_id=new_ext_id
        )
        if inferred_email is not None and inferred_email != existing.external_email:
            email_owner = await self._groups.get_by_external_email(inferred_email)
            if email_owner is not None and email_owner.id != group_id:
                raise ConflictError(
                    f"A group with externalEmail {inferred_email!r} already exists.",
                    code="uniqueness",
                )

        to_add = working_members - current_members
        to_remove = current_members - working_members
        await self._validate_tenant_members(list(to_add))

        updated = await self._groups.update_external_group(
            group_id,
            name=new_name,
            external_id=new_ext_id,
            external_email=inferred_email,
            external_synced_at=datetime.now(UTC),
            sync_stale=False,
        )
        if updated is None:  # pragma: no cover
            raise NotFoundError("Group not found.")

        added = 0
        for uid in to_add:
            if await self._groups.add_member(group_id=group_id, user_id=uid, added_by=None):
                added += 1
        removed = 0
        for uid in to_remove:
            if await self._groups.remove_member(group_id=group_id, user_id=uid):
                removed += 1

        await self._emit(
            action=AuditAction.SCIM_GROUP_SYNCED,
            resource_type="group",
            resource_id=str(updated.id),
            metadata={
                "display_name": updated.name,
                "external_id": updated.external_id,
                "added_count": added,
                "removed_count": removed,
            },
        )
        members = await self._groups.list_members(group_id)
        return updated, members

    async def delete_group(self, group_id: UUID) -> None:
        existing = await self._get_external_group_or_404(group_id)
        if not await self._groups.delete(group_id):
            raise NotFoundError("Group not found.")
        await self._emit(
            action=AuditAction.SCIM_GROUP_DELETED,
            resource_type="group",
            resource_id=str(existing.id),
            metadata={
                "display_name": existing.name,
                "external_id": existing.external_id,
            },
        )


__all__ = [
    "MAX_DISPLAY_NAME_LENGTH",
    "MAX_SCIM_PAGE_SIZE",
    "MAX_SCIM_TOKEN_NAME_LENGTH",
    "ScimService",
    "ScimTokenService",
]
