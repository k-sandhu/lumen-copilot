"""Permissioned read-only cloud data-warehouse query service (ADR-0037, #1065)."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal
from app.connectors.postgres import DirectReadFailure
from app.connectors.sql_protocol import (
    AsyncHostResolver,
    PreparedQuery,
    QueryConnector,
    WarehouseRowPage,
    validate_readonly_sql,
)
from app.connectors.sql_registry import get_query_connector
from app.core.config import Settings
from app.core.direct_postgres_settings import DirectViewSetting
from app.core.errors import ConflictError, DependencyError, NotFoundError, ValidationError
from app.core.warehouse_settings import DirectWarehouseTarget
from app.db.repositories import GroupRepository, SecretRepository
from app.db.tenant_context import bind_tenant
from app.domain.audit import AuditAction, AuditActor
from app.domain.direct_query import MAX_OFFSET, QueryRejected, View
from app.domain.entities import AuditOutcome, SecretKind
from app.domain.warehouse_query import QueryCapability, SchemaTableInfo, WarehouseHealth
from app.services.audit import AuditSink
from app.services.direct_postgres_service import (
    DirectQueryPage,
    QueryEvidence,
    granted_columns,
)
from app.services.query_governor import QueryGovernor, bounded_target
from app.services.secrets_service import build_secrets_service

_CURSOR_MAX = 512


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _decode(value: str) -> bytes:
    decoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if _b64(decoded) != value:
        raise ValueError("noncanonical encoding")
    return decoded


def blocked_internal_hosts(settings: Settings) -> frozenset[str]:
    """Collect all Lumen internal data-plane hosts to deny on warehouse egress (ADR-0037)."""
    hosts = {
        (urlsplit(address).hostname or "").rstrip(".").lower()
        for address in (
            settings.database_url,
            settings.redis_url,
            settings.celery_broker_url,
            settings.celery_result_backend,
            settings.opensearch_url,
            settings.s3_endpoint_url,
            settings.sandbox_runner_url,
        )
        if address
    }
    return frozenset(h for h in hosts if h)


class WarehouseQueryService:
    """Authorize, cost-gate, execute, and audit cloud warehouse reads."""

    def __init__(
        self,
        *,
        target_lookup: Callable[[str], DirectWarehouseTarget | None],
        connector_factory: Callable[[DirectWarehouseTarget], QueryConnector],
        groups_for_user: Callable[[Principal], Awaitable[frozenset[UUID]]],
        audit: AuditSink,
        cursor_key: str,
        request_id: str,
        source_ip: str,
        governor: QueryGovernor | None = None,
        secret_resolver: Callable[[DirectWarehouseTarget], Awaitable[DirectWarehouseTarget]]
        | None = None,
    ) -> None:
        self._target_lookup = target_lookup
        self._connector_factory = connector_factory
        self._groups = groups_for_user
        self._audit = audit
        self._governor = governor
        self._secret_resolver = secret_resolver
        self._cursor_key = hmac.digest(
            cursor_key.encode(), b"lumen/direct-warehouse/cursor", "sha256"
        )
        self._request_id = request_id
        self._source_ip = source_ip

    async def describe(
        self,
        *,
        principal: Principal,
        connection: str,
        view_alias: str,
    ) -> SchemaTableInfo:
        """Inspect INFORMATION_SCHEMA for an authorized warehouse view."""
        target = self._target_lookup(connection)
        if (
            target is None
            or not target.enabled
            or target.tenant_id != principal.tenant_id
            or principal.user_id not in target.source_principals
        ):
            raise NotFoundError("Direct data source is unavailable.")
        config = next((item for item in target.views if item.alias == view_alias), None)
        if config is None:
            raise NotFoundError("Direct data source is unavailable.")
        groups = await self._groups(principal)
        if not granted_columns(config, principal, groups):
            raise NotFoundError("Direct data source is unavailable.")
        resolved = (
            await self._secret_resolver(target) if self._secret_resolver is not None else target
        )
        connector = self._connector_factory(resolved)
        deadline = asyncio.get_running_loop().time() + resolved.timeout_seconds
        return await connector.describe(target=resolved, view=config.view(), deadline=deadline)

    async def health(
        self,
        *,
        principal: Principal,
        connection: str,
    ) -> WarehouseHealth:
        """Run a read-only health check for a tenant-scoped warehouse target."""
        target = self._target_lookup(connection)
        if target is None or not target.enabled or target.tenant_id != principal.tenant_id:
            raise NotFoundError("Direct data source is unavailable.")
        resolved = (
            await self._secret_resolver(target) if self._secret_resolver is not None else target
        )
        connector = self._connector_factory(resolved)
        deadline = asyncio.get_running_loop().time() + min(resolved.timeout_seconds, 10.0)
        return await connector.health(target=resolved, deadline=deadline)

    async def query(
        self,
        *,
        principal: Principal,
        connection: str,
        statement: str,
        parameters: Mapping[str, object],
        limit: int | None = None,
        cursor: str | None = None,
        selected_view: str | None = None,
        operation_id: UUID | None = None,
    ) -> DirectQueryPage:
        started = time.monotonic()
        try:
            result, reauthorize, deadline, receipt_meta = await self._query(
                principal,
                connection,
                statement,
                parameters,
                limit,
                cursor,
                selected_view,
                operation_id,
            )
        except (ConflictError, DependencyError) as control:
            await self._record(principal, AuditOutcome.DENIED, started, reason=control.code)
            raise
        except NotFoundError:
            await self._record(principal, AuditOutcome.DENIED, started, reason="scope")
            raise
        except QueryRejected as exc:
            await self._record(principal, AuditOutcome.DENIED, started, reason=exc.reason)
            code = {
                "invalid_cursor": "direct_query_invalid_cursor",
                "column_scope": "direct_query_column_denied",
                "forbidden_sql_construct": "direct_query_forbidden_sql",
                "multi_statement_rejected": "direct_query_forbidden_sql",
            }.get(exc.reason, "direct_query_invalid")
            raise ValidationError("Direct query was rejected.", code=code) from None
        except (DirectReadFailure, TimeoutError) as exc:
            reason = exc.reason if isinstance(exc, DirectReadFailure) else "direct_query_timeout"
            denied_reasons = {
                "direct_query_role_denied",
                "warehouse_scan_budget_exceeded",
                "warehouse_region_denied",
                "warehouse_egress_denied",
            }
            outcome = AuditOutcome.DENIED if reason in denied_reasons else AuditOutcome.ERROR
            await self._record(principal, outcome, started, reason=reason)
            raise DependencyError("Direct data source is unavailable.", code=reason) from None
        except asyncio.CancelledError:
            await self._record(principal, AuditOutcome.ERROR, started, reason="cancelled")
            raise

        await self._record(
            principal,
            AuditOutcome.ALLOWED,
            started,
            result=result,
            authorize=reauthorize,
            deadline=deadline,
            extra_metadata=receipt_meta,
        )
        if asyncio.get_running_loop().time() >= deadline:
            raise DependencyError("Database query timed out.", code="direct_query_timeout")
        return result

    async def _query(
        self,
        principal: Principal,
        connection: str,
        statement: str,
        parameters: Mapping[str, object],
        limit: int | None,
        cursor: str | None,
        selected_view: str | None,
        operation_id: UUID | None,
    ) -> tuple[DirectQueryPage, Callable[[], Awaitable[None]], float, dict[str, object]]:
        loop = asyncio.get_running_loop()
        admission_time = loop.time()
        if (
            not isinstance(connection, str)
            or not isinstance(statement, str)
            or not isinstance(parameters, Mapping)
            or (cursor is not None and not isinstance(cursor, str))
        ):
            raise QueryRejected()

        target = self._target_lookup(connection)
        if target is None or not target.enabled or target.tenant_id != principal.tenant_id:
            raise NotFoundError("Direct data source is unavailable.")
        subject = target.source_principals.get(principal.user_id)
        if subject is None:
            raise NotFoundError("Direct data source is unavailable.")

        query = validate_readonly_sql(statement, dialect=target.sql_dialect)
        if selected_view is not None and query.view != selected_view:
            raise NotFoundError("Direct data source is unavailable.")

        deadline = admission_time + target.timeout_seconds
        async with asyncio.timeout_at(deadline):
            config = next((item for item in target.views if item.alias == query.view), None)
            if config is None:
                raise NotFoundError("Direct data source is unavailable.")
            try:
                groups = await self._groups(principal)
            except Exception:  # noqa: BLE001 — fail closed on membership failure
                raise DirectReadFailure("direct_query_membership_unavailable") from None
            allowed = granted_columns(config, principal, groups)
            if not allowed:
                raise NotFoundError("Direct data source is unavailable.")

            page_size = target.max_rows if limit is None else limit
            if type(page_size) is not int or not 1 <= page_size <= target.max_rows:
                raise QueryRejected("invalid_limit")

            view = config.view()
            execution_target = (
                await self._secret_resolver(target) if self._secret_resolver is not None else target
            )
            connector = self._connector_factory(execution_target)

            # First prepare at offset=0 to obtain canonical SQL structure for cursor binding.
            # If cursor is supplied, verify signature and re-prepare with validated offset.
            offset = 0
            evidence_id = uuid4()
            occurred_at: datetime | None = None

            prepared = await connector.prepare(
                target=execution_target,
                view=view,
                query=query,
                allowed_columns=allowed,
                parameters=parameters,
                tenant_value=str(principal.tenant_id),
                principal_value=subject,
                limit=page_size + 1,
                offset=0,
                deadline=deadline,
            )
            binding = self._binding(principal, target, config, prepared, groups, allowed)
            if cursor is not None:
                offset, evidence_id, occurred_at = self._read_cursor(cursor, binding)
                prepared = await connector.prepare(
                    target=execution_target,
                    view=view,
                    query=query,
                    allowed_columns=allowed,
                    parameters=parameters,
                    tenant_value=str(principal.tenant_id),
                    principal_value=subject,
                    limit=page_size + 1,
                    offset=offset,
                    deadline=deadline,
                )

            started = datetime.now(UTC)

            async def reauthorize() -> None:
                fresh = self._target_lookup(connection)
                if (
                    fresh is None
                    or fresh != target
                    or fresh.source_principals.get(principal.user_id) != subject
                ):
                    raise NotFoundError("Direct data source is unavailable.")
                try:
                    current_groups = await self._groups(principal)
                except Exception:  # noqa: BLE001 — fail closed
                    raise DependencyError(
                        "Direct data source is unavailable.",
                        code="direct_query_membership_unavailable",
                    ) from None
                if (
                    current_groups != groups
                    or granted_columns(config, principal, current_groups) != allowed
                ):
                    raise NotFoundError("Direct data source is unavailable.")

            governor = self._governor
            if governor is not None:
                param_values = tuple(p.value for p in prepared.parameters)
                await governor.admit(
                    target, operation_id or uuid4(), prepared.sql, param_values, deadline
                )
                await governor.check_running(reauthorize)
                rows_page = await self._execute_governed(
                    governor, connector, execution_target, view, prepared, deadline, reauthorize
                )
            else:
                rows_page = await connector.execute(
                    target=execution_target,
                    view=view,
                    prepared=prepared,
                    deadline=deadline,
                )
                await reauthorize()

            occurred_at = occurred_at or rows_page.occurred_at or started
            next_offset = offset + len(rows_page.rows)
            continuation = (
                self._make_cursor(next_offset, evidence_id, occurred_at, binding)
                if rows_page.has_more and next_offset > offset and next_offset <= MAX_OFFSET
                else None
            )
            page = DirectQueryPage(
                prepared.columns,
                rows_page.rows,
                QueryEvidence(evidence_id, target.alias, view.alias, occurred_at),
                config.display_timezone,
                rows_page.truncated or rows_page.has_more,
                continuation,
            )
            receipt_meta: dict[str, object] = {
                "dialect": target.dialect,
                "estimated_bytes": prepared.cost_estimate.estimated_bytes,
                "bytes_processed": rows_page.receipt.bytes_processed,
            }
            return page, reauthorize, deadline, receipt_meta

    async def _execute_governed(
        self,
        governor: QueryGovernor,
        connector: QueryConnector,
        target: DirectWarehouseTarget,
        view: View,
        prepared: PreparedQuery,
        deadline: float,
        authorize: Callable[[], Awaitable[None]],
    ) -> WarehouseRowPage:
        assert governor.lease is not None

        async def check_connection() -> None:
            await governor.check_running(authorize)

        operation = asyncio.create_task(
            connector.execute(
                target=target,
                view=view,
                prepared=prepared,
                deadline=deadline,
                execution_id=governor.lease.id,
                check_running=check_connection,
            )
        )
        try:
            while not operation.done():
                ready, _ = await asyncio.wait((operation,), timeout=0.1)
                if not ready:
                    await governor.check_running()
            return operation.result()
        finally:
            if not operation.done():
                operation.cancel()
            interrupted = False
            while not operation.done():
                try:
                    await asyncio.wait((operation,))
                except asyncio.CancelledError:
                    interrupted = True
            if interrupted:
                raise asyncio.CancelledError()

    def _binding(
        self,
        principal: Principal,
        target: DirectWarehouseTarget,
        policy: DirectViewSetting,
        prepared: PreparedQuery,
        groups: frozenset[UUID],
        allowed: frozenset[str],
    ) -> str:
        grants = sorted(
            (
                sorted(user.hex for user in grant.users),
                sorted(group.hex for group in grant.groups),
                sorted(grant.columns),
            )
            for grant in policy.grants
        )
        payload = json.dumps(
            [
                principal.tenant_id.hex,
                principal.user_id.hex,
                target.alias,
                target.dialect,
                target.generation,
                target.region,
                policy.model_dump(mode="json", exclude={"grants"}),
                grants,
                sorted(group.hex for group in groups),
                sorted(allowed),
                prepared.sql,
                [(p.name, p.kind.value, p.value) for p in prepared.parameters[:-1]],
            ],
            default=str,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hmac.digest(self._cursor_key, b"binding\0" + payload.encode(), "sha256").hex()

    def _make_cursor(
        self, offset: int, evidence_id: UUID, occurred_at: datetime, binding: str
    ) -> str:
        payload = json.dumps(
            [1, offset, evidence_id.hex, occurred_at.isoformat(), binding]
        ).encode()
        return _b64(payload) + "." + _b64(hmac.digest(self._cursor_key, payload, "sha256"))

    def _read_cursor(self, cursor: str, binding: str) -> tuple[int, UUID, datetime]:
        try:
            if len(cursor) > _CURSOR_MAX:
                raise ValueError("oversized")
            packed, signature = cursor.split(".")
            payload = _decode(packed)
            if not hmac.compare_digest(
                _decode(signature), hmac.digest(self._cursor_key, payload, "sha256")
            ):
                raise ValueError("bad integrity")
            version, offset, evidence, time_iso, recorded = json.loads(payload)
            if version != 1 or type(offset) is not int or not 1 <= offset <= MAX_OFFSET:
                raise ValueError("invalid fields")
            if not hmac.compare_digest(binding, recorded):
                raise ValueError("binding mismatch")
            occurred_at = datetime.fromisoformat(time_iso)
            if occurred_at.tzinfo is None:
                raise ValueError("missing timezone")
            return offset, UUID(hex=evidence), occurred_at
        except (TypeError, ValueError, OverflowError):
            raise QueryRejected("invalid_cursor") from None

    async def _record(
        self,
        principal: Principal,
        outcome: AuditOutcome,
        started: float,
        *,
        reason: str | None = None,
        result: DirectQueryPage | None = None,
        authorize: Callable[[], Awaitable[None]] | None = None,
        deadline: float | None = None,
        extra_metadata: Mapping[str, object] | None = None,
    ) -> None:
        metadata: dict[str, object] = {"duration_ms": round(1000 * (time.monotonic() - started))}
        if reason is not None:
            metadata["reason"] = reason
        if extra_metadata:
            metadata.update(extra_metadata)
        if result is not None:
            metadata.update(
                connection=result.evidence.connection,
                view=result.evidence.view,
                rows=len(result.rows),
                evidence_id=str(result.evidence.id),
                truncated=result.truncated,
            )
        if self._governor and self._governor.lease is not None:
            if result is not None:
                del metadata["connection"]
                del metadata["view"]
                metadata["view_digest"] = self._governor.digest(result.evidence.view)
            settlement = asyncio.create_task(
                self._governor.settle(outcome, metadata, authorize, deadline=deadline)
            )
            try:
                await asyncio.shield(settlement)
            except asyncio.CancelledError:
                while not settlement.done():
                    try:
                        await asyncio.wait((settlement,))
                    except asyncio.CancelledError:
                        continue
                settlement.result()
                raise
            return
        await self._audit.emit(
            action=AuditAction.RETRIEVAL_QUERY,
            actor=AuditActor.user(principal.user_id),
            outcome=outcome,
            resource_type="direct_warehouse",
            resource_id=str(result.evidence.id) if result is not None else "direct_warehouse",
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata=metadata,
            durable=True,
        )


def build_warehouse_query_service(
    *,
    principal: Principal,
    settings: Settings,
    session: AsyncSession,
    audit: AuditSink,
    request_id: str,
    source_ip: str,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: AsyncHostResolver | None = None,
) -> WarehouseQueryService:
    """Compose WarehouseQueryService with vault secret resolution, governor, and registry."""
    targets = {
        target.alias: bounded_target(target, settings)
        for target in settings.direct_warehouse_targets
    }
    governor = QueryGovernor(session, principal, settings, request_id, source_ip)
    blocked = blocked_internal_hosts(settings)

    async def groups(p: Principal) -> frozenset[UUID]:
        await bind_tenant(session, p.tenant_id)
        return await GroupRepository(session, p.tenant_id).group_ids_for_user(p.user_id)

    async def resolve_secret(target: DirectWarehouseTarget) -> DirectWarehouseTarget:
        if target.secret_ref is None:
            return target
        await bind_tenant(session, principal.tenant_id)
        secret_repo = SecretRepository(session, principal.tenant_id)
        secret = await secret_repo.get(target.secret_ref)
        if secret is None or secret.kind is not SecretKind.OTHER:
            raise NotFoundError("Direct data source is unavailable.")
        vault = build_secrets_service(
            session,
            settings=settings,
            tenant_id=principal.tenant_id,
            owner_id=secret.owner_id,
            roles=(),
            audit=audit,
            request_id=request_id,
            source_ip=source_ip,
        )
        plaintext = await vault.get_secret_plaintext(
            secret.id,
            accessor=AuditActor.system(),
            expected_kind=SecretKind.OTHER,
        )
        return target.model_copy(update={"credential": SecretStr(plaintext)})

    def make_connector(target: DirectWarehouseTarget) -> QueryConnector:
        return get_query_connector(
            target.sql_dialect,
            required_capability=QueryCapability.SCAN_COST_ESTIMATE,
            transport=transport,
            resolver=resolver,
            allowed_regions=settings.warehouse_allowed_regions or None,
            blocked_hosts=blocked,
        )

    return WarehouseQueryService(
        target_lookup=targets.get,
        connector_factory=make_connector,
        groups_for_user=groups,
        audit=audit,
        cursor_key=settings.jwt_secret,
        request_id=request_id,
        source_ip=source_ip,
        governor=governor,
        secret_resolver=resolve_secret,
    )


__all__ = [
    "WarehouseQueryService",
    "blocked_internal_hosts",
    "build_warehouse_query_service",
]
