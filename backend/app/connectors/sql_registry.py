"""Versioned capability-manifest registry for SQL QueryConnectors (ADR-0037, #1065)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache
from typing import Any

import httpx

from app.connectors.bigquery_sql import BIGQUERY_MANIFEST
from app.connectors.snowflake_sql import SNOWFLAKE_MANIFEST
from app.connectors.sql_protocol import (
    AsyncHostResolver,
    QueryConnector,
    QueryConnectorManifest,
)
from app.domain.warehouse_query import QueryCapability, SqlDialect


class UnknownQueryDialectError(KeyError):
    """No QueryConnector is registered for the requested SQL dialect (deny by default)."""


class MalformedQueryManifestError(RuntimeError):
    """A SQL QueryConnector manifest failed startup validation (ADR-0037)."""


_REQUIRED_QUERY_CAPABILITIES = frozenset(
    {
        QueryCapability.DESCRIBE,
        QueryCapability.PREPARE,
        QueryCapability.EXECUTE,
        QueryCapability.CANCEL,
        QueryCapability.HEALTH,
    }
)


def validate_manifest(manifest: object) -> QueryConnectorManifest:
    """Validate a single QueryConnectorManifest fail-closed at startup."""
    if not isinstance(manifest, QueryConnectorManifest):
        raise MalformedQueryManifestError("manifest must be a QueryConnectorManifest")
    if not isinstance(manifest.dialect, SqlDialect):
        raise MalformedQueryManifestError(f"unknown SQL dialect: {manifest.dialect!r}")
    if not isinstance(manifest.version, str) or not manifest.version.strip():
        raise MalformedQueryManifestError(f"{manifest.dialect.value}: missing manifest version")
    if manifest.supports_sync:
        raise MalformedQueryManifestError(
            f"{manifest.dialect.value}: query-only SQL connector must not declare sync capability"
        )
    if not callable(manifest.factory):
        raise MalformedQueryManifestError(
            f"{manifest.dialect.value}: manifest factory is missing or not callable"
        )
    if not isinstance(manifest.capabilities, frozenset) or not manifest.capabilities:
        raise MalformedQueryManifestError(
            f"{manifest.dialect.value}: manifest must declare non-empty capabilities"
        )
    unknown = [c for c in manifest.capabilities if not isinstance(c, QueryCapability)]
    if unknown:
        raise MalformedQueryManifestError(
            f"{manifest.dialect.value}: unknown capabilities {unknown!r}"
        )
    missing = _REQUIRED_QUERY_CAPABILITIES - manifest.capabilities
    if missing:
        names = sorted(c.value for c in missing)
        raise MalformedQueryManifestError(
            f"{manifest.dialect.value}: missing required query capabilities {names!r}"
        )
    return manifest


class QueryConnectorRegistry:
    """Validated registry of SQL QueryConnector manifests with capability filtering."""

    def __init__(self, manifests: Iterable[QueryConnectorManifest]) -> None:
        registered: dict[SqlDialect, QueryConnectorManifest] = {}
        for item in manifests:
            valid = validate_manifest(item)
            if valid.dialect in registered:
                raise MalformedQueryManifestError(
                    f"duplicate SQL query dialect {valid.dialect.value!r}"
                )
            registered[valid.dialect] = valid
        self._manifests = registered

    def dialects(self) -> frozenset[SqlDialect]:
        return frozenset(self._manifests)

    def manifest(self, dialect: SqlDialect | str) -> QueryConnectorManifest:
        try:
            key = dialect if isinstance(dialect, SqlDialect) else SqlDialect(dialect)
        except ValueError as exc:
            raise UnknownQueryDialectError(str(dialect)) from exc
        if key not in self._manifests:
            raise UnknownQueryDialectError(key.value)
        return self._manifests[key]

    def by_capability(self, capability: QueryCapability) -> tuple[QueryConnectorManifest, ...]:
        """Filter manifests by declared capability before resolution (ADR-0037)."""
        if not isinstance(capability, QueryCapability):
            raise MalformedQueryManifestError(f"unknown capability {capability!r}")
        return tuple(
            manifest
            for _, manifest in sorted(self._manifests.items(), key=lambda pair: pair[0].value)
            if capability in manifest.capabilities
        )

    def build(
        self,
        dialect: SqlDialect | str,
        *,
        required_capability: QueryCapability | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: AsyncHostResolver | None = None,
        allowed_regions: Mapping[str, Sequence[str]] | None = None,
        blocked_hosts: frozenset[str] = frozenset(),
    ) -> QueryConnector:
        manifest = self.manifest(dialect)
        if required_capability is not None and required_capability not in manifest.capabilities:
            raise UnknownQueryDialectError(
                f"{manifest.dialect.value} does not declare {required_capability.value}"
            )
        kwargs: dict[str, Any] = {
            "transport": transport,
            "resolver": resolver,
            "allowed_regions": allowed_regions,
            "blocked_hosts": blocked_hosts,
        }
        connector = manifest.factory(**kwargs)
        if not isinstance(connector, QueryConnector):
            raise MalformedQueryManifestError(
                f"{manifest.dialect.value}: factory output does not satisfy QueryConnector protocol"
            )
        return connector


@lru_cache(maxsize=1)
def default_query_registry() -> QueryConnectorRegistry:
    """Return the validated default cloud-warehouse SQL QueryConnector registry."""
    return QueryConnectorRegistry((BIGQUERY_MANIFEST, SNOWFLAKE_MANIFEST))


def registered_query_dialects() -> frozenset[SqlDialect]:
    return default_query_registry().dialects()


def get_query_manifest(dialect: SqlDialect | str) -> QueryConnectorManifest:
    return default_query_registry().manifest(dialect)


def get_query_connector(
    dialect: SqlDialect | str,
    *,
    required_capability: QueryCapability | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: AsyncHostResolver | None = None,
    allowed_regions: Mapping[str, Sequence[str]] | None = None,
    blocked_hosts: frozenset[str] = frozenset(),
) -> QueryConnector:
    return default_query_registry().build(
        dialect,
        required_capability=required_capability,
        transport=transport,
        resolver=resolver,
        allowed_regions=allowed_regions,
        blocked_hosts=blocked_hosts,
    )


__all__ = [
    "MalformedQueryManifestError",
    "QueryConnectorRegistry",
    "UnknownQueryDialectError",
    "default_query_registry",
    "get_query_connector",
    "get_query_manifest",
    "registered_query_dialects",
    "validate_manifest",
]
