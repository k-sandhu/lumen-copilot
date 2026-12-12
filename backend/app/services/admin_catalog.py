"""Governed PostgreSQL catalog management (spec 0051)."""

from __future__ import annotations

import asyncio
import hmac
import json
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError as InvalidModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal
from app.connectors.postgres import DirectReadFailure
from app.connectors.postgres_network import PostgresEgressDenied, approved_hostname
from app.connectors.postgres_sql import compile_query
from app.core.config import Settings
from app.core.database_catalog_settings import CatalogOperatorView, DatabaseCatalogPolicy
from app.core.errors import (
    AppError,
    ConflictError,
    DependencyError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from app.db.database_catalog import DatabaseCatalogRepository
from app.db.models import DatabaseCatalogSource
from app.db.query_leases import LeaseStore
from app.db.repositories import GroupRepository, SecretRepository, UserRepository
from app.db.tenant_context import bind_tenant
from app.domain.audit import AuditAction, AuditActor
from app.domain.direct_query import QueryRejected, parse_query
from app.domain.entities import AuditOutcome, Role, Secret, SecretKind
from app.services.audit import AuditSink, PermissionDeniedContext, audited_resource
from app.services.database_catalog_policy import (
    CatalogContents,
    CatalogExample,
    CatalogExampleTemplate,
    ViewCuration,
    catalog_policies,
    credential_stamp,
    effective_view,
)
from app.services.secrets_service import build_secrets_service

_HIDDEN = {
    "discoverable": False,
    "selectable": False,
    "filterable": False,
    "groupable": False,
    "sortable": False,
    "model_visible": False,
    "export_policy": "deny",
}
_PROBE_TIMEOUT = 6


def _missing() -> NotFoundError:
    return NotFoundError("Database source unavailable.")


def _stale() -> ConflictError:
    return ConflictError("Reload database source.", code="database_catalog_stale")


def _invalid() -> ValidationError:
    return ValidationError("Database catalog input rejected.", code="database_catalog_invalid")


def _unavailable() -> DependencyError:
    return DependencyError(
        "Database source check unavailable.", code="database_catalog_unavailable"
    )


def _label(alias: str) -> str:
    return alias.replace("_", " ").title()


class AdminCatalog:
    def __init__(
        self,
        *,
        principal: Principal,
        settings: Settings,
        session: AsyncSession,
        audit: AuditSink,
        denials: PermissionDeniedContext,
    ) -> None:
        denials.assert_user(principal.tenant_id, principal.user_id)
        self._actor = principal
        self._settings = settings
        self._db = session
        self._audit = audit
        self._denials = denials
        self._request_id = denials.request_id
        self._source_ip = denials.source_ip
        self._tenant = principal.tenant_id
        self._users = UserRepository(session, self._tenant)
        self._groups = GroupRepository(session, self._tenant)
        self._source = DatabaseCatalogRepository(session, self._tenant)
        self._secret = SecretRepository(session, self._tenant)
        self._policies = catalog_policies(settings, self._tenant)
        self._key = hmac.digest(
            settings.jwt_secret.encode(), b"database-catalog/v1/" + self._tenant.bytes, "sha256"
        )

    async def _require_admin(self) -> None:
        await bind_tenant(self._db, self._tenant)
        user = await self._users.get(self._actor.user_id, refresh=True)
        if not self._actor.has_role(Role.ADMIN) or user is None or Role.ADMIN not in user.roles:
            raise ForbiddenError()

    async def _event(
        self, operation: str, source: UUID | None, outcome: AuditOutcome, code: str | None = None
    ) -> None:
        await self._audit.emit(
            action=AuditAction.RETRIEVAL_QUERY,
            actor=AuditActor.user(self._actor.user_id),
            resource_type="database_catalog",
            resource_id=str(source) if source is not None else "directory",
            outcome=outcome,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={"operation": operation, **({"reason": code} if code is not None else {})},
        )

    @asynccontextmanager
    async def _operation(self, operation: str, source: UUID | None = None) -> AsyncIterator[None]:
        try:
            await self._require_admin()
            yield
            await self._event(operation, source, AuditOutcome.ALLOWED)
            await self._db.commit()
        except AppError as exc:
            await self._db.rollback()
            if source is not None and isinstance(exc, ForbiddenError | NotFoundError):
                # The resource wrapper records these independently of the request transaction.
                raise
            await bind_tenant(self._db, self._tenant)
            await self._event(
                operation,
                source,
                AuditOutcome.DENIED if exc.status < 500 else AuditOutcome.ERROR,
                exc.code,
            )
            await self._db.commit()
            raise
        except BaseException:
            await self._db.rollback()
            raise

    def _policy(self, alias: str) -> DatabaseCatalogPolicy:
        if alias not in self._policies:
            raise _missing()
        return self._policies[alias]

    async def _get(self, identifier: UUID, revision: int | None = None) -> DatabaseCatalogSource:
        row = await self._source.get(identifier)
        if row is None:
            raise _missing()
        if revision is not None and row.revision != revision:
            raise _stale()
        return row

    async def _save(
        self, identifier: UUID, revision: int, **updates: object
    ) -> DatabaseCatalogSource:
        await LeaseStore(self._db, self._tenant).lock_tenant()
        row = await self._source.compare_and_swap(identifier, revision, **updates)
        if row is None:
            raise _stale()
        return row

    async def _credential(self, policy: DatabaseCatalogPolicy, reference: UUID | None) -> Secret:
        if reference is None or reference != policy.secret_ref:
            raise _missing()
        secret = await self._secret.get(reference)
        if secret is None or secret.kind is not SecretKind.POSTGRES_READ:
            raise _missing()
        return secret

    async def _registration(
        self,
        policy: DatabaseCatalogPolicy,
        connection: Mapping[str, object],
        reference: UUID | None,
    ) -> None:
        if set(connection) != {"host", "port", "database", "tls_mode"} or not isinstance(
            connection["host"], str
        ):
            raise _invalid()
        try:
            host = approved_hostname(connection["host"])
            required_host = approved_hostname(policy.host)
        except ValueError:
            raise _invalid() from None
        if (
            host != required_host
            or type(connection["port"]) is not int
            or connection["port"] != policy.port
            or connection["database"] != policy.database
            or connection["tls_mode"] != "verify-full"
        ):
            raise _missing()
        await self._credential(policy, reference)

    async def _health(self, row: DatabaseCatalogSource) -> str:
        if row.state != "validated":
            return row.state
        policy = self._policies.get(row.policy_alias)
        if policy is None or policy.generation != row.policy_generation or not row.fingerprint:
            return "drifted"
        try:
            key = await self._credential(policy, row.secret_ref)
        except NotFoundError:
            return "drifted"
        return "validated" if row.credential_stamp == credential_stamp(key) else "drifted"

    async def _row(self, row: DatabaseCatalogSource) -> dict[str, Any]:
        state = await self._health(row)
        policy = self._policies.get(row.policy_alias)
        return {
            "id": row.id,
            "name": row.name,
            "policy_alias": row.policy_alias,
            "state": state,
            "revision": row.revision,
            "validated_at": row.validated_at,
            "query_available": bool(
                policy
                and policy.activate_queries
                and state == "validated"
                and any(view.grants for view in self._contents(row).views.values())
            ),
        }

    @staticmethod
    def _contents(row: DatabaseCatalogSource) -> CatalogContents:
        try:
            return CatalogContents.model_validate(row.catalog)
        except InvalidModel:
            raise _unavailable() from None

    async def _detail(self, row: DatabaseCatalogSource) -> dict[str, Any]:
        status = await self._row(row)
        contents = self._contents(row)
        policy = self._policies.get(row.policy_alias)
        views = [
            self._view_details(view, contents.views.get(view.alias), row, status["state"])
            for view in (policy.views if policy and row.validated_at is not None else ())
        ]
        return {"source": status, "views": views}

    @staticmethod
    def _view_details(
        view: CatalogOperatorView,
        curated: ViewCuration | None,
        row: DatabaseCatalogSource,
        state: str,
    ) -> dict[str, Any]:
        edited = {} if curated is None else {field.alias: field for field in curated.columns}
        columns = []
        for column in view.columns:
            patch = edited.get(column.alias)
            columns.append(
                {
                    "alias": column.alias,
                    "label": _label(column.alias),
                    "kind": column.kind,
                    "description": patch.description if patch else None,
                    "unit": patch.unit if patch else column.unit,
                    "currency": patch.currency if patch else None,
                    "policy": patch.policy.model_dump() if patch else dict(_HIDDEN),
                    "allowed_policy": column.allowed_operations(),
                }
            )
        return {
            "alias": view.alias,
            "label": _label(view.alias),
            "description": curated.description if curated else None,
            "columns": columns,
            "grants": [grant.model_dump() for grant in curated.grants] if curated else [],
            "examples": [
                {
                    "id": example.id,
                    "question": example.question,
                    "verified_at": example.verified_at,
                    "status": "verified"
                    if (
                        example.view_revision == curated.revision
                        and example.policy_generation == row.policy_generation
                        and example.fingerprint == row.fingerprint
                        and state == "validated"
                    )
                    else "stale",
                }
                for example in curated.examples
            ]
            if curated
            else [],
        }

    def _digest(self, content: object) -> str:
        return hmac.digest(
            self._key, json.dumps(content, sort_keys=True, default=str).encode(), "sha256"
        ).hex()

    def _cursor(self, source_id: UUID) -> str:
        return f"v1.{source_id.hex}.{self._digest(source_id.hex)}"

    def _after(self, token: str | None) -> UUID | None:
        if token is None:
            return None
        try:
            version, opaque, digest = token.split(".")
            if (
                version != "v1"
                or len(opaque) != 32
                or not hmac.compare_digest(self._digest(opaque), digest)
            ):
                raise ValueError()
            return UUID(hex=opaque)
        except (TypeError, ValueError):
            raise _invalid() from None

    async def list_policies(self) -> dict[str, Any]:
        async with self._operation("list_policies"):
            return {
                "items": [
                    {"policy_alias": p.policy_alias, "label": p.label}
                    for p in sorted(self._policies.values(), key=lambda policy: policy.policy_alias)
                ]
            }

    async def list_sources(self, limit: int = 25, cursor: str | None = None) -> dict[str, Any]:
        async with self._operation("list_sources"):
            if not 1 <= limit <= 100:
                raise _invalid()
            rows = await self._source.list_page(limit + 1, self._after(cursor))
            return {
                "items": [await self._row(row) for row in rows[:limit]],
                "next_cursor": self._cursor(rows[limit - 1].id) if len(rows) > limit else None,
            }

    async def create_source(
        self, name: str, policy_alias: str, connection: Mapping[str, object], secret_ref: UUID
    ) -> dict[str, Any]:
        async with self._operation("create"):
            policy = self._policy(policy_alias)
            await self._registration(policy, connection, secret_ref)
            try:
                row = await self._source.create(name, policy_alias, policy.generation, secret_ref)
            except IntegrityError:
                raise ConflictError("Database policy already registered.") from None
            return await self._detail(row)

    @audited_resource("database_catalog.read", "database_catalog", "source_id")
    async def get_source(self, source_id: UUID) -> dict[str, Any]:
        async with self._operation("inspect", source_id):
            return await self._detail(await self._get(source_id))

    @audited_resource("database_catalog.update", "database_catalog", "source_id")
    async def update_source(
        self,
        source_id: UUID,
        revision: int,
        name: str | None = None,
        connection: Mapping[str, object] | None = None,
        secret_ref: UUID | None = None,
    ) -> dict[str, Any]:
        async with self._operation("update", source_id):
            row = await self._get(source_id, revision)
            updates: dict[str, object] = {}
            if name is not None:
                updates["name"] = name
            if connection is not None or secret_ref is not None:
                if connection is None or secret_ref is None:
                    raise _invalid()
                policy = self._policy(row.policy_alias)
                await self._registration(policy, connection, secret_ref)
                updates.update(
                    policy_generation=policy.generation,
                    secret_ref=secret_ref,
                    state="disabled" if row.state == "disabled" else "ready",
                    fingerprint=None,
                    credential_stamp=None,
                )
            if not updates:
                raise _invalid()
            return await self._detail(await self._save(source_id, revision, **updates))

    async def _probe(self, policy: DatabaseCatalogPolicy, plaintext: str) -> str:
        from app.connectors.postgres_catalog import inspect_catalog

        return await inspect_catalog(policy, plaintext)

    @audited_resource("database_catalog.validate", "database_catalog", "source_id")
    async def validate_source(self, source_id: UUID, revision: int) -> dict[str, Any]:
        failure = False
        # Reserve the attempt before I/O. No application transaction stays
        # open through DNS, TLS or metadata inspection.
        async with self._operation("probe", source_id):
            row = await self._get(source_id, revision)
            if row.state == "disabled":
                raise ConflictError("Database source disabled.")
            policy = self._policy(row.policy_alias)
            try:
                secret = await self._credential(policy, row.secret_ref)
            except NotFoundError:
                raise _unavailable() from None
            if not await self._source.reserve_probe(source_id, revision):
                raise _unavailable()
            vault = build_secrets_service(
                self._db,
                settings=self._settings,
                tenant_id=self._tenant,
                owner_id=secret.owner_id,
                roles=(),
                audit=self._audit,
                request_id=self._request_id,
                source_ip=self._source_ip,
            )
            plaintext = await vault.get_secret_plaintext(
                secret.id,
                accessor=AuditActor.system(),
                expected_kind=SecretKind.POSTGRES_READ,
            )
            await self._db.commit()
            try:
                async with asyncio.timeout(_PROBE_TIMEOUT):
                    fingerprint = await self._probe(policy, plaintext)
                    failure = re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None
            except (TimeoutError, DirectReadFailure, PostgresEgressDenied):
                failure = True
                fingerprint = None
            await self._require_admin()
            try:
                current = await self._credential(policy, secret.id)
                failure |= credential_stamp(secret) != credential_stamp(current)
            except NotFoundError:
                failure = True
            latest = await self._save(
                source_id,
                revision,
                policy_generation=policy.generation,
                state="drifted" if failure else "validated",
                fingerprint=None if failure else fingerprint,
                validated_at=datetime.now(UTC) if not failure else row.validated_at,
                credential_stamp=None if failure else credential_stamp(secret),
            )
            if failure:
                await self._db.commit()
                raise _unavailable()
            return await self._detail(latest)

    @audited_resource("database_catalog.disable", "database_catalog", "source_id")
    async def disable_source(self, source_id: UUID, revision: int) -> dict[str, Any]:
        async with self._operation("disable", source_id):
            current = await self._get(source_id, revision)
            row = await self._save(source_id, revision, state="disabled")
            await LeaseStore(self._db, self._tenant).pause(
                current.policy_alias, include_waiting=True
            )
            return await self._detail(row)

    def _approved_view(self, row: DatabaseCatalogSource, alias: str) -> CatalogOperatorView:
        policy = self._policy(row.policy_alias)
        view = next((view for view in policy.views if view.alias == alias), None)
        if view is None or row.validated_at is None:
            raise _missing()
        return view

    async def _validate_view(self, operator: CatalogOperatorView, curated: ViewCuration) -> None:
        allowed = {column.alias: column.allowed_operations() for column in operator.columns}
        edited = {column.alias: column for column in curated.columns}
        if len(edited) != len(curated.columns):
            raise _invalid()
        for alias, column in edited.items():
            if alias not in allowed or any(
                value in (True, "allow") and value != allowed[alias][operation]
                for operation, value in column.policy.model_dump().items()
            ):
                raise _invalid()
        subjects = set()
        for grant in curated.grants:
            key = grant.kind, grant.subject_id
            repository = self._users if grant.kind == "user" else self._groups
            if (
                key in subjects
                or len(grant.columns) != len(set(grant.columns))
                or not set(grant.columns) <= edited.keys()
                or await repository.get(grant.subject_id) is None
            ):
                raise _invalid()
            subjects.add(key)

    @audited_resource("database_catalog.curate", "database_catalog", "source_id")
    async def curate_view(
        self,
        source_id: UUID,
        view_alias: str,
        revision: int,
        description: str,
        columns: Sequence[Mapping[str, object]],
        grants: Sequence[Mapping[str, object]],
    ) -> dict[str, Any]:
        async with self._operation("curate", source_id):
            row = await self._get(source_id, revision)
            operator = self._approved_view(row, view_alias)
            contents = self._contents(row)
            prior = contents.views.get(view_alias)
            try:
                curated = ViewCuration.model_validate(
                    {
                        "description": description,
                        "columns": columns,
                        "grants": grants,
                        "revision": prior.revision + 1 if prior is not None else 1,
                        "examples": prior.examples if prior is not None else [],
                    }
                )
            except InvalidModel:
                raise _invalid() from None
            await self._validate_view(operator, curated)
            contents.views[view_alias] = curated
            return await self._detail(
                await self._save(
                    source_id,
                    revision,
                    catalog=contents.model_dump(mode="json", exclude_defaults=True),
                )
            )

    @audited_resource("database_catalog.verify_example", "database_catalog", "source_id")
    async def verify_example(
        self,
        source_id: UUID,
        view_alias: str,
        revision: int,
        question: str,
        statement: str,
        parameters: Mapping[str, object],
    ) -> dict[str, Any]:
        async with self._operation("verify_example", source_id):
            row = await self._get(source_id, revision)
            operator = self._approved_view(row, view_alias)
            contents = self._contents(row)
            curated = contents.views.get(view_alias)
            if curated is None or not row.fingerprint or await self._health(row) != "validated":
                raise _missing()
            await self._validate_view(operator, curated)
            try:
                query = parse_query(statement)
                if query.view != view_alias or len(curated.examples) >= 32:
                    raise _invalid()
                view = effective_view(operator, curated).view()
                compile_query(
                    query,
                    view,
                    allowed_columns=frozenset(column.alias for column in view.columns),
                    parameters=parameters,
                    tenant_value=str(self._tenant),
                    principal_value="template-verification",
                    limit=1,
                    offset=0,
                )
                curated.examples.append(
                    CatalogExample(
                        id=uuid4(),
                        question=question,
                        verified_at=datetime.now(UTC),
                        view_revision=curated.revision,
                        policy_generation=row.policy_generation,
                        fingerprint=row.fingerprint,
                        template=CatalogExampleTemplate.from_verified_query(query, view),
                    )
                )
            except (QueryRejected, InvalidModel):
                raise _invalid() from None
            return await self._detail(
                await self._save(
                    source_id,
                    revision,
                    catalog=contents.model_dump(mode="json", exclude_defaults=True),
                )
            )


def build_admin_catalog(
    *,
    principal: Principal,
    settings: Settings,
    session: AsyncSession,
    audit: AuditSink,
    denials: PermissionDeniedContext,
) -> AdminCatalog:
    return AdminCatalog(
        principal=principal,
        settings=settings,
        session=session,
        audit=audit,
        denials=denials,
    )
