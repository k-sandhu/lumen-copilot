"""Idempotent least-privilege PostgreSQL role & grant bootstrapper (#131).

Separates the privileged migration/table-owner role (``MIGRATION_DATABASE_URL``)
from the runtime application role (``DATABASE_URL``, e.g. ``lumen_app``) so
PostgreSQL row-level security (spec 0004 §2.1, #17) and append-only audit-log
tamper-evidence (spec 0004 §2.4) actually bite in every deployment:

* The runtime role is created/re-hardened as ``LOGIN NOSUPERUSER NOBYPASSRLS
  NOCREATEDB NOCREATEROLE NOREPLICATION``.
* It receives least-privilege DML (``SELECT, INSERT, UPDATE, DELETE``) on
  application tables and ``USAGE, SELECT`` on sequences in ``public``, plus
  matching ``ALTER DEFAULT PRIVILEGES FOR ROLE <owner>`` for future migrations.
* ``public.audit_events`` is restricted to ``SELECT, INSERT`` ONLY — no
  ``UPDATE``, ``DELETE``, or ``TRUNCATE`` (spec 0004 §2.4).
* ``public.alembic_version`` has all privileges revoked from the runtime role so
  application code cannot alter migration state.

Run via the container entrypoint right after ``alembic upgrade head`` (or as a
standalone CLI)::

    python -m app.db.role_bootstrap

All SQL stays inside ``app/db/`` per ADR-0004.
"""

from __future__ import annotations

import argparse
import asyncio
import re
from dataclasses import dataclass
from typing import Final

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)

DEFAULT_APP_ROLE: Final = "lumen_app"
APPEND_ONLY_TABLES: Final[tuple[str, ...]] = ("audit_events",)
MIGRATION_INTERNAL_TABLES: Final[tuple[str, ...]] = ("alembic_version",)

# Strict unquoted-safe PostgreSQL identifier grammar (max NAMEDATALEN - 1 = 63).
_PG_IDENTIFIER_RE: Final = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _validate_identifier(value: str, *, field: str) -> str:
    if not _PG_IDENTIFIER_RE.fullmatch(value):
        raise ValueError(
            f"Invalid PostgreSQL identifier for {field}: {value!r} "
            "(must match ^[a-z_][a-z0-9_]{0,62}$)"
        )
    return value


def _quote_ident(identifier: str) -> str:
    return f'"{identifier}"'


def _quote_literal(value: str) -> str:
    escaped = value.replace("'", "''")
    return f"'{escaped}'"


@dataclass(frozen=True, slots=True)
class RoleBootstrapSpec:
    """Validated parameters for provisioning/syncing the least-privilege app role."""

    owner_role: str
    app_role: str
    database: str
    app_password: str | None = None
    schema: str = "public"

    def __post_init__(self) -> None:
        _validate_identifier(self.owner_role, field="owner_role")
        _validate_identifier(self.app_role, field="app_role")
        _validate_identifier(self.database, field="database")
        _validate_identifier(self.schema, field="schema")
        if self.app_role == self.owner_role:
            raise ValueError(
                f"Application DB role ({self.app_role!r}) must be distinct from the "
                f"migration/owner role ({self.owner_role!r}) so Postgres RLS bites (#131)"
            )


@dataclass(frozen=True, slots=True)
class RolePosture:
    """Observed PostgreSQL role flags and audit-table privileges for the live role."""

    role_name: str
    is_superuser: bool
    bypass_rls: bool
    can_create_db: bool
    can_create_role: bool
    audit_can_select: bool
    audit_can_insert: bool
    audit_can_update: bool
    audit_can_delete: bool
    audit_can_truncate: bool

    @property
    def is_least_privilege(self) -> bool:
        """True when RLS cannot be bypassed and audit_events is strictly append-only."""
        return (
            not self.is_superuser
            and not self.bypass_rls
            and not self.can_create_db
            and not self.can_create_role
            and self.audit_can_select
            and self.audit_can_insert
            and not self.audit_can_update
            and not self.audit_can_delete
            and not self.audit_can_truncate
        )


def spec_from_urls(
    *,
    migration_database_url: str,
    app_database_url: str,
    schema: str = "public",
) -> RoleBootstrapSpec:
    """Derive a validated :class:`RoleBootstrapSpec` from the two configured DSNs."""
    owner = make_url(migration_database_url)
    app = make_url(app_database_url)

    for label, parsed in (("MIGRATION_DATABASE_URL", owner), ("DATABASE_URL", app)):
        if not parsed.drivername.startswith("postgresql"):
            raise ValueError(f"{label} must be a PostgreSQL URL (got driver {parsed.drivername!r})")
        if not parsed.username:
            raise ValueError(f"{label} must specify a PostgreSQL username")
        if not parsed.database:
            raise ValueError(f"{label} must specify a PostgreSQL database name")

    assert owner.username is not None
    assert owner.database is not None
    assert app.username is not None
    assert app.database is not None

    if owner.database != app.database:
        raise ValueError(
            f"MIGRATION_DATABASE_URL database ({owner.database!r}) and DATABASE_URL "
            f"database ({app.database!r}) must match"
        )

    return RoleBootstrapSpec(
        owner_role=owner.username,
        app_role=app.username,
        database=owner.database,
        app_password=app.password,
        schema=schema,
    )


def build_role_bootstrap_statements(spec: RoleBootstrapSpec) -> tuple[str, ...]:
    """Build idempotent PostgreSQL DDL/DCL statements for least-privilege runtime access.

    The returned SQL:
    1. Creates the runtime role (if absent) or re-hardens it (if present) with
       ``LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION``.
    2. Grants ``CONNECT`` on the database and ``USAGE`` (never ``CREATE``) on the schema.
    3. Grants ``SELECT, INSERT, UPDATE, DELETE`` on all existing tables and
       ``USAGE, SELECT`` on all existing sequences in the schema.
    4. Configures ``ALTER DEFAULT PRIVILEGES FOR ROLE <owner>`` so future tables
       and sequences created by Alembic automatically grant DML to the app role.
    5. Locks down append-only tables (``audit_events``) to ``SELECT, INSERT`` ONLY
       (no ``UPDATE``, ``DELETE``, or ``TRUNCATE`` — spec 0004 §2.4).
    6. Revokes all privileges on internal migration tables (``alembic_version``).
    """
    app_ident = _quote_ident(spec.app_role)
    owner_ident = _quote_ident(spec.owner_role)
    db_ident = _quote_ident(spec.database)
    schema_ident = _quote_ident(spec.schema)
    app_lit = _quote_literal(spec.app_role)

    role_flags = "LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION"
    password_clause = (
        f" PASSWORD {_quote_literal(spec.app_password)}" if spec.app_password is not None else ""
    )

    statements: list[str] = [
        (
            "DO $$\n"
            "BEGIN\n"
            f"    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {app_lit}) THEN\n"
            f"        CREATE ROLE {app_ident} {role_flags}{password_clause};\n"
            "    ELSE\n"
            f"        ALTER ROLE {app_ident} {role_flags}{password_clause};\n"
            "    END IF;\n"
            "END\n"
            "$$"
        ),
        f"GRANT CONNECT ON DATABASE {db_ident} TO {app_ident}",
        f"REVOKE CREATE ON SCHEMA {schema_ident} FROM {app_ident}",
        f"GRANT USAGE ON SCHEMA {schema_ident} TO {app_ident}",
        (
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
            f"IN SCHEMA {schema_ident} TO {app_ident}"
        ),
        f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {schema_ident} TO {app_ident}",
        (
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner_ident} IN SCHEMA {schema_ident} "
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {app_ident}"
        ),
        (
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner_ident} IN SCHEMA {schema_ident} "
            f"GRANT USAGE, SELECT ON SEQUENCES TO {app_ident}"
        ),
    ]

    for table in APPEND_ONLY_TABLES:
        _validate_identifier(table, field="append_only_table")
        qualified = f"{schema_ident}.{_quote_ident(table)}"
        regclass_lit = _quote_literal(f"{spec.schema}.{table}")
        statements.append(
            "DO $$\n"
            "BEGIN\n"
            f"    IF to_regclass({regclass_lit}) IS NOT NULL THEN\n"
            f"        REVOKE ALL ON TABLE {qualified} FROM {app_ident};\n"
            f"        REVOKE UPDATE, DELETE, TRUNCATE ON TABLE {qualified} FROM PUBLIC;\n"
            f"        GRANT SELECT, INSERT ON TABLE {qualified} TO {app_ident};\n"
            "    END IF;\n"
            "END\n"
            "$$"
        )

    for table in MIGRATION_INTERNAL_TABLES:
        _validate_identifier(table, field="migration_internal_table")
        qualified = f"{schema_ident}.{_quote_ident(table)}"
        regclass_lit = _quote_literal(f"{spec.schema}.{table}")
        statements.append(
            "DO $$\n"
            "BEGIN\n"
            f"    IF to_regclass({regclass_lit}) IS NOT NULL THEN\n"
            f"        REVOKE ALL ON TABLE {qualified} FROM {app_ident};\n"
            "    END IF;\n"
            "END\n"
            "$$"
        )

    return tuple(statements)


async def apply_role_bootstrap(
    spec: RoleBootstrapSpec,
    *,
    migration_database_url: str,
) -> None:
    """Apply all role-bootstrap statements atomically using the privileged owner DSN."""
    engine = create_async_engine(migration_database_url, poolclass=NullPool, future=True)
    try:
        async with engine.begin() as conn:
            for statement in build_role_bootstrap_statements(spec):
                await conn.execute(text(statement))
    finally:
        await engine.dispose()


async def verify_app_role_posture(
    app_database_url: str,
    *,
    schema: str = "public",
) -> RolePosture:
    """Connect using ``app_database_url`` and inspect its live role flags & audit grants."""
    _validate_identifier(schema, field="schema")
    audit_regclass = f"{schema}.audit_events"
    engine = create_async_engine(app_database_url, poolclass=NullPool, future=True)
    try:
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        """
                        SELECT
                            r.rolname,
                            r.rolsuper,
                            r.rolbypassrls,
                            r.rolcreatedb,
                            r.rolcreaterole,
                            has_table_privilege(current_user, :audit_tbl, 'SELECT') AS can_select,
                            has_table_privilege(current_user, :audit_tbl, 'INSERT') AS can_insert,
                            has_table_privilege(current_user, :audit_tbl, 'UPDATE') AS can_update,
                            has_table_privilege(current_user, :audit_tbl, 'DELETE') AS can_delete,
                            has_table_privilege(
                                current_user, :audit_tbl, 'TRUNCATE'
                            ) AS can_truncate
                        FROM pg_roles r
                        WHERE r.rolname = current_user
                        """
                    ),
                    {"audit_tbl": audit_regclass},
                )
            ).one()
    finally:
        await engine.dispose()

    return RolePosture(
        role_name=str(row.rolname),
        is_superuser=bool(row.rolsuper),
        bypass_rls=bool(row.rolbypassrls),
        can_create_db=bool(row.rolcreatedb),
        can_create_role=bool(row.rolcreaterole),
        audit_can_select=bool(row.can_select),
        audit_can_insert=bool(row.can_insert),
        audit_can_update=bool(row.can_update),
        audit_can_delete=bool(row.can_delete),
        audit_can_truncate=bool(row.can_truncate),
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Idempotently provision and synchronize the least-privilege app DB role (#131)."
    )
    parser.add_argument(
        "--require-migration-url",
        action="store_true",
        help="Fail with non-zero exit if MIGRATION_DATABASE_URL is not configured.",
    )
    return parser.parse_args(argv)


async def _main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    settings = get_settings()
    if not settings.migration_database_url:
        if args.require_migration_url:
            raise SystemExit("MIGRATION_DATABASE_URL must be set to bootstrap the app DB role")
        log.info("db.role_bootstrap.skipped", reason="migration_database_url_unset")
        return

    spec = spec_from_urls(
        migration_database_url=settings.migration_database_url,
        app_database_url=settings.database_url,
    )
    await apply_role_bootstrap(spec, migration_database_url=settings.migration_database_url)
    log.info(
        "db.role_bootstrap.complete",
        owner_role=spec.owner_role,
        app_role=spec.app_role,
        database=spec.database,
    )


if __name__ == "__main__":  # pragma: no cover — CLI entrypoint
    asyncio.run(_main())
