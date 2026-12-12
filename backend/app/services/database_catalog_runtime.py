"""Resolve current, operator-activated database catalog sources for authorized reads."""

from __future__ import annotations

from uuid import UUID

from pydantic import SecretStr
from pydantic import ValidationError as InvalidModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal
from app.core.config import Settings
from app.core.direct_postgres_settings import DirectPostgresTarget
from app.core.errors import NotFoundError
from app.db.database_catalog import DatabaseCatalogRepository
from app.db.models import DatabaseCatalogSource
from app.db.query_leases import LeaseStore
from app.db.repositories import SecretRepository
from app.db.tenant_context import bind_tenant
from app.domain.audit import AuditActor
from app.domain.entities import Secret, SecretKind
from app.services.audit import AuditSink
from app.services.database_catalog_policy import (
    CatalogContents,
    catalog_policies,
    credential_stamp,
    effective_view,
)
from app.services.query_governor import bounded_target
from app.services.secrets_service import build_secrets_service


class CatalogRuntime:
    def __init__(
        self,
        *,
        principal: Principal,
        settings: Settings,
        session: AsyncSession,
        audit: AuditSink,
        request_id: str,
        source_ip: str,
    ) -> None:
        self._principal = principal
        self._settings = settings
        self._db = session
        self._audit = audit
        self._request_id = request_id
        self._source_ip = source_ip
        self._repository = DatabaseCatalogRepository(session, principal.tenant_id)
        self._secrets = SecretRepository(session, principal.tenant_id)
        self._policies = catalog_policies(settings, principal.tenant_id)

    async def _snapshot(
        self,
        row: DatabaseCatalogSource,
    ) -> tuple[DirectPostgresTarget, Secret] | None:
        policy = self._policies.get(row.policy_alias)
        if (
            policy is None
            or not policy.activate_queries
            or row.state != "validated"
            or row.policy_generation != policy.generation
            or not row.fingerprint
            or row.secret_ref is None
            or row.secret_ref != policy.secret_ref
            or self._principal.user_id not in policy.source_principals
        ):
            return None
        secret = await self._secrets.get(row.secret_ref)
        if (
            secret is None
            or secret.kind is not SecretKind.POSTGRES_READ
            or credential_stamp(secret) != row.credential_stamp
        ):
            return None
        try:
            catalog = CatalogContents.model_validate(row.catalog)
            views = tuple(
                effective_view(operator, curated)
                for operator in policy.views
                if (curated := catalog.views.get(operator.alias)) is not None and curated.grants
            )
            if not views:
                return None
            target = policy.target(
                "catalog-metadata-only",
                fingerprint=row.fingerprint,
                source_id=row.id,
                revision=row.revision,
                views=views,
            )
        except (InvalidModel, KeyError):
            return None
        return bounded_target(target, self._settings), secret

    async def visible(self) -> list[DirectPostgresTarget]:
        if not self._policies:
            return []
        await bind_tenant(self._db, self._principal.tenant_id)
        result = []
        for row in await self._repository.active():
            if (snapshot := await self._snapshot(row)) is not None:
                result.append(snapshot[0])
        return result

    async def find(self, alias: str) -> DirectPostgresTarget | None:
        if alias not in self._policies:
            return None
        await bind_tenant(self._db, self._principal.tenant_id)
        row = await self._repository.policy_source(alias)
        if row is None or (snapshot := await self._snapshot(row)) is None:
            return None
        return snapshot[0]

    async def read_target(self, expected: DirectPostgresTarget) -> DirectPostgresTarget:
        await bind_tenant(self._db, self._principal.tenant_id)
        row = await self._repository.policy_source(expected.alias)
        if (
            row is None
            or (snapshot := await self._snapshot(row)) is None
            or snapshot[0] != expected
        ):
            raise NotFoundError("Database source unavailable.")
        _, secret = snapshot
        vault = build_secrets_service(
            self._db,
            settings=self._settings,
            tenant_id=self._principal.tenant_id,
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
        return expected.model_copy(update={"password": SecretStr(plaintext)})

    async def mark_drift(self, source: UUID, revision: int) -> None:
        await bind_tenant(self._db, self._principal.tenant_id)
        store = LeaseStore(self._db, self._principal.tenant_id)
        await store.lock_tenant()
        changed = await self._repository.compare_and_swap(
            source, revision, state="drifted", fingerprint=None
        )
        if changed is not None:
            await store.pause(changed.policy_alias, include_waiting=True)
