"""Row-level-security backstop tests — INV-1 the point of #17 (spec 0004 §2.1).

Two layers, both offline-safe:

* **Offline unit** — the ``app.db.tenant_context`` helpers are a no-op on a
  non-Postgres engine (the in-memory SQLite the rest of the suite uses), so RLS
  wiring never breaks the offline tests. Runs everywhere.

* **Live Postgres** (skipped when PG is unreachable, mirroring
  ``test_db_migration.py``) — the behavioural proof. Against a **disposable
  throwaway database** (never the app/CI DB — the #70 lesson) with the real
  migrations applied (so RLS is ENABLED+FORCED with the policies), it asserts:

  - **fail-closed, no GUC:** a tenant-scoped query with **no** ``app.tenant_id``
    set returns ZERO rows (and a write is rejected) — absence of a grant is
    denial (spec 0004 §1);
  - **cross-tenant read blocked even without a predicate:** with the GUC bound to
    tenant A, a raw ``SELECT`` carrying **no** ``tenant_id`` predicate (the
    repository predicate deliberately bypassed) returns only A's rows — the RLS
    backstop is what makes a *forgotten* predicate safe (INV-1);
  - **cross-tenant write blocked:** with the GUC bound to A, inserting a row whose
    ``tenant_id`` is B is rejected by the policy ``WITH CHECK``;
  - **positive:** with the GUC bound to A, A's own rows read back normally — RLS
    permits exactly the bound tenant.

The live legs run the migrations as the connecting role (which becomes the table
owner); ``FORCE ROW LEVEL SECURITY`` is what makes the policy bind that owner —
the test would pass spuriously without FORCE, so it is the real assertion.
"""

from __future__ import annotations

import ast
import os
import re
import socket
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import pytest
import pytest_asyncio
from sqlalchemy import Boolean, Column, MetaData, Table, Uuid, bindparam, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db.tenant_context import BYPASS_SENTINEL, bind_bypass, bind_tenant
from tests._db_helpers import copy_sqlite_schema
from tests._live_helpers import (
    SYNTHETIC_TEST_DATABASE_URL,
    postgres_live_skip_reason,
    worker_database_name,
)
from tests._retrieval_helpers import UUIDDocumentResolver

import app.db.models  # noqa: F401  isort: skip — register tables on Base.metadata

# ---------------------------------------------------------------------------
# Offline: the GUC helpers no-op on a non-Postgres engine (the SQLite suite).
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def sqlite_session() -> AsyncIterator[AsyncSession]:
    """An in-memory SQLite session (no RLS) — proves the helpers no-op here."""
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as sess:
            yield sess
    finally:
        await engine.dispose()


async def test_bind_tenant_is_noop_on_sqlite(sqlite_session: AsyncSession) -> None:
    """``bind_tenant`` must not error / must change nothing on SQLite.

    RLS and ``set_config`` are Postgres-only; on the offline SQLite engine the
    helper returns without touching the connection, so the rest of the suite is
    unaffected by the #17 wiring. A plain ``SELECT 1`` still works afterwards.
    """
    await bind_tenant(sqlite_session, uuid.uuid4())
    await bind_bypass(sqlite_session)
    result = await sqlite_session.execute(text("SELECT 1"))
    assert result.scalar_one() == 1


# ---------------------------------------------------------------------------
# Offline schema-contract & live-guard regression tests (#551).
# ---------------------------------------------------------------------------

_RAW_INSERT_PATTERN = re.compile(
    r"INSERT\s+INTO\s+(?P<table>[a-z_][a-z0-9_]*)\s*\((?P<cols>[^)]+)\)\s*VALUES",
    re.IGNORECASE | re.DOTALL,
)

RLS_DOCUMENT_INSERT_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "owner_id",
    "collection_id",
    "filename",
    "mime_type",
    "size_bytes",
    "storage_key",
    "status",
    "acl_enforced",
    "kind",
)

RLS_DOCUMENT_INSERT_SQL: str = (
    f"INSERT INTO documents ({', '.join(RLS_DOCUMENT_INSERT_COLUMNS)}) VALUES ("
    ":id, :tenant_id, :owner_id, :collection_id, :filename, :mime_type, "
    ":size_bytes, :storage_key, :status, :acl_enforced, :kind)"
)

_RLS_DOCUMENT_INSERT_STMT = text(RLS_DOCUMENT_INSERT_SQL).bindparams(
    bindparam("id", type_=Uuid(as_uuid=True)),
    bindparam("tenant_id", type_=Uuid(as_uuid=True)),
    bindparam("owner_id", type_=Uuid(as_uuid=True)),
    bindparam("collection_id", type_=Uuid(as_uuid=True)),
)


def _document_table() -> Table:
    """Return the SQLAlchemy ``Table`` backing :class:`app.db.models.Document`."""
    table = app.db.models.Document.__table__
    assert isinstance(table, Table)
    return table


def required_raw_insert_columns(table: Table) -> frozenset[str]:
    """Return every NOT NULL column lacking a DB ``server_default`` (#551)."""
    return frozenset(
        col.name for col in table.columns if not col.nullable and col.server_default is None
    )


def extract_raw_insert_column_sets(sql: str, table_name: str) -> list[frozenset[str]]:
    """Extract column sets from every ``INSERT INTO <table_name> (...) VALUES`` statement."""
    results: list[frozenset[str]] = []
    for match in _RAW_INSERT_PATTERN.finditer(sql):
        if match.group("table").lower() != table_name.lower():
            continue
        cols = frozenset(
            col.strip().strip('"').lower() for col in match.group("cols").split(",") if col.strip()
        )
        results.append(cols)
    return results


def assert_raw_insert_covers_required_columns(
    sql: str, table: Table, *, label: str = "raw insert"
) -> None:
    """Assert every ``INSERT INTO <table>`` in ``sql`` supplies all required model columns."""
    required = required_raw_insert_columns(table)
    valid = frozenset(col.name for col in table.columns)
    column_sets = extract_raw_insert_column_sets(sql, table.name)
    assert column_sets, f"{label}: no INSERT INTO {table.name} (...) VALUES statement found"
    for idx, cols in enumerate(column_sets, start=1):
        missing = sorted(required - cols)
        unknown = sorted(cols - valid)
        assert not missing, (
            f"{label} (#{idx}): INSERT INTO {table.name} omits required NOT NULL column(s) "
            f"without server_default: {missing}"
        )
        assert (
            not unknown
        ), f"{label} (#{idx}): INSERT INTO {table.name} references unknown column(s): {unknown}"


def _extract_python_file_raw_inserts(path: Path, table_name: str) -> list[str]:
    """Return every SQL string literal containing ``INSERT INTO <table_name> (...) VALUES``."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if extract_raw_insert_column_sets(node.value, table_name):
                found.append(node.value)
    return found


async def seed_rls_document(
    sess: AsyncSession,
    *,
    doc_id: uuid.UUID,
    tenant_id: uuid.UUID,
    owner_id: uuid.UUID,
    collection_id: uuid.UUID,
    filename: str = "taxes.pdf",
    mime_type: str = "application/pdf",
    size_bytes: int = 10,
    storage_key: str | None = None,
    status: str = "ready",
    acl_enforced: bool = False,
    kind: str = "document",
    acl_principals: list[str] | None = None,
    acl_synced_at: datetime | None = None,
) -> None:
    """Seed a ``documents`` row with every required NOT NULL model column (#551)."""
    await sess.execute(
        _RLS_DOCUMENT_INSERT_STMT,
        {
            "id": doc_id,
            "tenant_id": tenant_id,
            "owner_id": owner_id,
            "collection_id": collection_id,
            "filename": filename,
            "mime_type": mime_type,
            "size_bytes": size_bytes,
            "storage_key": storage_key or f"{tenant_id}/{doc_id}",
            "status": status,
            "acl_enforced": acl_enforced,
            "kind": kind,
        },
    )
    if acl_principals is not None or acl_synced_at is not None:
        await sess.execute(
            update(app.db.models.Document)
            .where(app.db.models.Document.id == doc_id)
            .values(acl_principals=acl_principals, acl_synced_at=acl_synced_at)
        )


async def test_rls_document_insert_sql_matches_document_model_and_executes(
    sqlite_session: AsyncSession,
) -> None:
    """Schema-drift regression (#551): ``RLS_DOCUMENT_INSERT_SQL`` satisfies ``Document``."""
    from app.db.repositories import CollectionRepository, TenantRepository, UserRepository
    from app.domain.entities import Role as EntityRole

    doc_table = _document_table()
    required = required_raw_insert_columns(doc_table)
    assert "acl_enforced" in required
    assert "kind" in required
    assert_raw_insert_covers_required_columns(
        RLS_DOCUMENT_INSERT_SQL, doc_table, label="RLS_DOCUMENT_INSERT_SQL"
    )

    tenant = await TenantRepository(sqlite_session).create(name="Schema Contract Tenant")
    user = await UserRepository(sqlite_session, tenant.id).create(
        email=f"u-{uuid.uuid4()}@t.test",
        password_hash="h",
        roles=[EntityRole.MEMBER],
    )
    coll = await CollectionRepository(sqlite_session, tenant.id).create(owner_id=user.id, name="C")
    doc_upload, doc_acl = uuid.uuid4(), uuid.uuid4()
    await seed_rls_document(
        sqlite_session,
        doc_id=doc_upload,
        tenant_id=tenant.id,
        owner_id=user.id,
        collection_id=coll.id,
        acl_enforced=False,
    )
    await seed_rls_document(
        sqlite_session,
        doc_id=doc_acl,
        tenant_id=tenant.id,
        owner_id=user.id,
        collection_id=coll.id,
        filename="mirrored.pdf",
        acl_enforced=True,
        acl_principals=[f"user:{user.id}"],
        acl_synced_at=datetime.now(UTC),
    )
    await sqlite_session.flush()

    rows = [
        tuple(row)
        for row in (
            await sqlite_session.execute(
                select(
                    app.db.models.Document.id,
                    app.db.models.Document.acl_enforced,
                    app.db.models.Document.acl_principals,
                    app.db.models.Document.kind,
                )
                .where(app.db.models.Document.tenant_id == tenant.id)
                .order_by(app.db.models.Document.filename)
            )
        ).all()
    ]
    assert rows == [
        (doc_acl, True, [f"user:{user.id}"], "document"),
        (doc_upload, False, None, "document"),
    ]


def test_all_live_raw_document_inserts_cover_required_model_columns() -> None:
    """Every current-head raw ``INSERT INTO documents`` in live tests supplies required columns."""
    doc_table = _document_table()
    assert_raw_insert_covers_required_columns(
        RLS_DOCUMENT_INSERT_SQL, doc_table, label="RLS_DOCUMENT_INSERT_SQL"
    )
    tests_dir = Path(__file__).resolve().parent
    live_test_files = (
        tests_dir / "test_rls.py",
        tests_dir / "test_media_review_live.py",
        tests_dir / "test_db_migration.py",
    )
    checked = 1  # RLS_DOCUMENT_INSERT_SQL checked above
    for path in live_test_files:
        for idx, sql in enumerate(_extract_python_file_raw_inserts(path, "documents"), start=1):
            assert_raw_insert_covers_required_columns(sql, doc_table, label=f"{path.name}[{idx}]")
            checked += 1
    assert checked >= 5


def test_document_insert_contract_fails_on_missing_or_drifted_required_column() -> None:
    """Negative schema-drift proof (#551): missing ``acl_enforced`` or new NOT NULL column fails."""
    doc_table = _document_table()
    cols_without_acl = [c for c in RLS_DOCUMENT_INSERT_COLUMNS if c != "acl_enforced"]
    legacy_sql = (
        f"INSERT INTO documents ({', '.join(cols_without_acl)}) "
        f"VALUES ({', '.join(':' + c for c in cols_without_acl)})"
    )
    with pytest.raises(AssertionError, match="acl_enforced"):
        assert_raw_insert_covers_required_columns(legacy_sql, doc_table, label="legacy")

    drifted_meta = MetaData()
    drifted_table = Table(
        "documents",
        drifted_meta,
        *[col._copy() for col in doc_table.columns],
        Column("future_required_flag", Boolean, nullable=False),
    )
    with pytest.raises(AssertionError, match="future_required_flag"):
        assert_raw_insert_covers_required_columns(
            RLS_DOCUMENT_INSERT_SQL, drifted_table, label="drifted"
        )


def test_postgres_live_skip_guard_handles_synthetic_and_reachable_targets() -> None:
    """Synthetic conftest DSN skips without connecting; reachable explicit DSN runs (#551)."""
    synthetic_reason = postgres_live_skip_reason(SYNTHETIC_TEST_DATABASE_URL)
    assert synthetic_reason is not None
    assert "not explicitly configured" in synthetic_reason

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        open_port = listener.getsockname()[1]

        # Explicit reachable DB must NOT skip — any auth/setup error must fail loudly.
        assert (
            postgres_live_skip_reason(
                f"postgresql+asyncpg://lumen:wrong@127.0.0.1:{open_port}/lumen"
            )
            is None
        )

    # Now the port is closed: explicit unreachable DB skips with an explicit reason.
    closed_reason = postgres_live_skip_reason(
        f"postgresql+asyncpg://lumen:lumen_local_dev@127.0.0.1:{open_port}/lumen",
        tcp_timeout=0.2,
    )
    assert closed_reason is not None
    assert "not reachable" in closed_reason


# ---------------------------------------------------------------------------
# Live Postgres: the RLS behavioural proof. Skipped when PG is unreachable.
# ---------------------------------------------------------------------------

_PG_URL = os.environ.get("DATABASE_URL", SYNTHETIC_TEST_DATABASE_URL)
_PG_SKIP_REASON = postgres_live_skip_reason(_PG_URL)


def _swap_db(url: str, dbname: str) -> str:
    return urlunparse(urlparse(url)._replace(path=f"/{dbname}"))


_live = pytest.mark.skipif(
    _PG_SKIP_REASON is not None,
    reason=_PG_SKIP_REASON or "",
)

_BACKEND_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _alembic_config():  # type: ignore[no-untyped-def]
    from alembic.config import Config

    cfg = Config(os.path.join(_BACKEND_ROOT, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(_BACKEND_ROOT, "alembic"))
    return cfg


@_live
async def test_rls_backstop_isolates_tenants_on_postgres() -> None:
    """Migrated Postgres enforces INV-1 even with the repo predicate bypassed.

    Creates a disposable DB, runs ``alembic upgrade head`` (so RLS is applied),
    seeds two tenants A and B each with a collection (under the bypass GUC), then
    asserts the four RLS invariants above. The temp DB is dropped in teardown.

    **The RLS-sensitive assertions connect as a dedicated NON-superuser app role**
    created in the throwaway DB, because a superuser / ``BYPASSRLS`` role ignores
    row-level security entirely — ``FORCE ROW LEVEL SECURITY`` binds the table
    *owner* but not a superuser. The local compose ``lumen`` role happens to be a
    superuser, so testing as it would prove nothing. This mirrors the deployment
    requirement: **the application must connect as a least-privilege, non-BYPASSRLS
    role** for the backstop to bite (see the PR notes / residual risk). The seed
    and migrations run as the owner; only the policy checks run as the app role.
    """
    import asyncio

    from alembic import command

    tmp_db = worker_database_name(f"lumen_rlstest_{uuid.uuid4().hex[:12]}")
    app_role = f"lumen_rls_app_{uuid.uuid4().hex[:8]}"
    app_pw = "rls_test_pw"  # noqa: S105 — throwaway role in a throwaway DB
    admin_url = _swap_db(_PG_URL, "postgres")
    tmp_url = _swap_db(_PG_URL, tmp_db)
    # The app-role DSN: same host/db, swapped credentials. asyncpg DSN form.
    parsed = urlparse(tmp_url)
    app_url = urlunparse(
        parsed._replace(netloc=f"{app_role}:{app_pw}@{parsed.hostname}:{parsed.port}")
    )

    admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{tmp_db}"'))
            # A NON-superuser, NON-bypassrls login role — the realistic app role.
            # CREATE ROLE is DDL: the password is a literal (a fixed throwaway
            # constant in a throwaway DB — no bound param, no injection surface).
            create_role = (
                f'CREATE ROLE "{app_role}" LOGIN ' f"PASSWORD '{app_pw}' NOSUPERUSER NOBYPASSRLS"
            )
            await conn.execute(text(create_role))
    finally:
        await admin.dispose()

    orig = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = tmp_url
    from app.core.config import get_settings

    get_settings.cache_clear()
    engine = create_async_engine(tmp_url)  # owner connection (runs the seed)
    app_engine = create_async_engine(app_url)  # least-privilege app connection
    try:
        # env.py spins up its own event loop (asyncio.run); run alembic off-thread.
        await asyncio.to_thread(command.upgrade, _alembic_config(), "head")

        # Grant the app role just enough to exercise the scoped tables. RLS still
        # gates *which rows* it sees; the grants only let it issue the statements.
        async with engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            for tbl in ("tenants", "users", "collections"):
                await conn.execute(
                    text(f'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {tbl} TO "{app_role}"')
                )

        tenant_a = uuid.uuid4()
        tenant_b = uuid.uuid4()
        coll_a = uuid.uuid4()
        coll_b = uuid.uuid4()
        user_a = uuid.uuid4()
        user_b = uuid.uuid4()

        owner_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        app_factory = async_sessionmaker(bind=app_engine, expire_on_commit=False)

        # --- seed both tenants under the bypass sentinel (system path) --------
        async with owner_factory() as sess:
            await bind_bypass(sess)
            for tid, uid, cid in ((tenant_a, user_a, coll_a), (tenant_b, user_b, coll_b)):
                await sess.execute(
                    text("INSERT INTO tenants (id, name) VALUES (:id, :name)"),
                    {"id": tid, "name": f"Tenant {tid}"},
                )
                await sess.execute(
                    text(
                        "INSERT INTO users (id, tenant_id, email, password_hash, roles) "
                        "VALUES (:id, :tid, :email, 'h', ARRAY['member'])"
                    ),
                    {"id": uid, "tid": tid, "email": f"u-{uid}@t.test"},
                )
                await sess.execute(
                    text(
                        "INSERT INTO collections (id, tenant_id, owner_id, name) "
                        "VALUES (:id, :tid, :oid, 'C')"
                    ),
                    {"id": cid, "tid": tid, "oid": uid},
                )
            await sess.commit()

        # --- fail-closed: NO GUC set → a scoped query returns ZERO rows -------
        async with app_factory() as sess:
            rows = (await sess.execute(text("SELECT id FROM collections"))).scalars().all()
            assert rows == [], "with no app.tenant_id GUC, RLS must return no rows (fail closed)"

        # --- bound to A, NO predicate → only A's rows (backstop for INV-1) ----
        async with app_factory() as sess:
            await bind_tenant(sess, tenant_a)
            # Deliberately no `WHERE tenant_id = ...` — the repository predicate
            # is what we are *bypassing*; RLS alone must isolate.
            rows = (await sess.execute(text("SELECT id, tenant_id FROM collections"))).all()
            ids = {r[0] for r in rows}
            assert ids == {coll_a}, "RLS must hide tenant B's rows from tenant A"
            assert all(r[1] == tenant_a for r in rows)

        # --- bound to A, cross-tenant WRITE → rejected by WITH CHECK ----------
        async with app_factory() as sess:
            await bind_tenant(sess, tenant_a)
            with pytest.raises(Exception):  # noqa: B017,PT011 — any DB policy error
                await sess.execute(
                    text(
                        "INSERT INTO collections (id, tenant_id, owner_id, name) "
                        "VALUES (:id, :tid, :oid, 'X')"
                    ),
                    {"id": uuid.uuid4(), "tid": tenant_b, "oid": user_b},
                )
                await sess.flush()
            await sess.rollback()

        # --- positive: bound to A, A's own row reads back normally ------------
        async with app_factory() as sess:
            await bind_tenant(sess, tenant_a)
            row = (
                await sess.execute(
                    text("SELECT id FROM collections WHERE id = :id"), {"id": coll_a}
                )
            ).scalar_one_or_none()
            assert row == coll_a

        # --- the bypass sentinel can never equal a real tenant_id (a uuid) ----
        assert BYPASS_SENTINEL == "bypass"
        # Sanity: prove the assertions above actually ran under RLS — the app role
        # is neither superuser nor bypassrls (otherwise the test is vacuous).
        async with app_engine.connect() as conn:
            attrs = (
                await conn.execute(
                    text(
                        "SELECT rolsuper, rolbypassrls FROM pg_roles "
                        "WHERE rolname = current_user"
                    )
                )
            ).one()
            assert attrs == (False, False), "app role must be NON-superuser, NON-bypassrls"
    finally:
        await engine.dispose()
        await app_engine.dispose()
        if orig is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = orig
        get_settings.cache_clear()
        admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{tmp_db}" WITH (FORCE)'))
                await conn.execute(text(f'DROP ROLE IF EXISTS "{app_role}"'))
        finally:
            await admin.dispose()


@_live
async def test_parallel_call_scopes_keep_rls_isolation_on_postgres() -> None:
    """#412 / ADR-0016 §5 "parallel RLS isolation": concurrent per-call scopes
    stay tenant-isolated under real Postgres RLS.

    The concurrent tool executor opens one fresh session per call and binds the
    tenant GUC on each (``chat_runtime._call_scope``). This is the live proof
    that the mechanism is sound under REAL parallelism: four call-scope-shaped
    workers (two bound to tenant A, two to B) start together behind a barrier,
    then each runs the predicate-free ``SELECT`` (repository predicate
    deliberately bypassed) — every worker must see exactly its own tenant's
    rows. ``SET LOCAL``-semantics binding is per transaction, so concurrent
    sessions on pooled connections must never leak a GUC across workers.
    Connects as a NON-superuser, NON-bypassrls app role (a superuser would make
    the test vacuous — see the test above).
    """
    import asyncio

    from alembic import command

    tmp_db = worker_database_name(f"lumen_rls412_{uuid.uuid4().hex[:12]}")
    app_role = f"lumen_rls412_app_{uuid.uuid4().hex[:8]}"
    app_pw = "rls_test_pw"  # noqa: S105 — throwaway role in a throwaway DB
    admin_url = _swap_db(_PG_URL, "postgres")
    tmp_url = _swap_db(_PG_URL, tmp_db)
    parsed = urlparse(tmp_url)
    app_url = urlunparse(
        parsed._replace(netloc=f"{app_role}:{app_pw}@{parsed.hostname}:{parsed.port}")
    )

    admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{tmp_db}"'))
            create_role = (
                f'CREATE ROLE "{app_role}" LOGIN ' f"PASSWORD '{app_pw}' NOSUPERUSER NOBYPASSRLS"
            )
            await conn.execute(text(create_role))
    finally:
        await admin.dispose()

    orig = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = tmp_url
    from app.core.config import get_settings

    get_settings.cache_clear()
    engine = create_async_engine(tmp_url)
    app_engine = create_async_engine(app_url)
    try:
        await asyncio.to_thread(command.upgrade, _alembic_config(), "head")
        async with engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            for tbl in ("tenants", "users", "collections"):
                await conn.execute(
                    text(f'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {tbl} TO "{app_role}"')
                )

        tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
        coll_a, coll_b = uuid.uuid4(), uuid.uuid4()
        user_a, user_b = uuid.uuid4(), uuid.uuid4()
        owner_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        app_factory = async_sessionmaker(bind=app_engine, expire_on_commit=False)

        async with owner_factory() as sess:
            await bind_bypass(sess)
            for tid, uid, cid in ((tenant_a, user_a, coll_a), (tenant_b, user_b, coll_b)):
                await sess.execute(
                    text("INSERT INTO tenants (id, name) VALUES (:id, :name)"),
                    {"id": tid, "name": f"Tenant {tid}"},
                )
                await sess.execute(
                    text(
                        "INSERT INTO users (id, tenant_id, email, password_hash, roles) "
                        "VALUES (:id, :tid, :email, 'h', ARRAY['member'])"
                    ),
                    {"id": uid, "tid": tid, "email": f"u-{uid}@t.test"},
                )
                await sess.execute(
                    text(
                        "INSERT INTO collections (id, tenant_id, owner_id, name) "
                        "VALUES (:id, :tid, :oid, 'C')"
                    ),
                    {"id": cid, "tid": tid, "oid": uid},
                )
            await sess.commit()

        # --- four concurrent call scopes, interleaved tenants, one barrier ----
        started = 0
        all_started = asyncio.Event()

        async def _call_scope_reads(tenant_id: uuid.UUID) -> set[uuid.UUID]:
            nonlocal started
            # The exact per-call-scope shape the #412 executor uses: fresh
            # session → bind_tenant → (handler's) reads → close.
            async with app_factory() as sess:
                await bind_tenant(sess, tenant_id)
                started += 1
                if started >= 4:
                    all_started.set()
                # Hold every worker inside its bound transaction until ALL four
                # are bound — the overlap is real, not sequential.
                await asyncio.wait_for(all_started.wait(), timeout=10)
                rows = (await sess.execute(text("SELECT id, tenant_id FROM collections"))).all()
                assert all(r[1] == tenant_id for r in rows), "cross-tenant row leaked"
                return {r[0] for r in rows}

        results = await asyncio.gather(
            _call_scope_reads(tenant_a),
            _call_scope_reads(tenant_b),
            _call_scope_reads(tenant_a),
            _call_scope_reads(tenant_b),
        )
        assert results[0] == results[2] == {coll_a}
        assert results[1] == results[3] == {coll_b}
    finally:
        await engine.dispose()
        await app_engine.dispose()
        if orig is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = orig
        get_settings.cache_clear()
        admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{tmp_db}" WITH (FORCE)'))
                await conn.execute(text(f'DROP ROLE IF EXISTS "{app_role}"'))
        finally:
            await admin.dispose()


@_live
async def test_chat_runtime_call_scopes_keep_rls_isolation_on_postgres() -> None:
    """#412 / #433 round-2: the REAL runtime composition under live RLS.

    Drives an actual :class:`~app.services.chat_runtime.ChatRuntime` — not a
    hand-shaped session pattern — through a three-search fan-out turn on a
    migrated throwaway Postgres, connected as a NON-superuser, NON-bypassrls
    app role. The injected retrieval factory executes a REAL predicate-free
    ``SELECT`` on whatever session the runtime hands it, so this exercises the
    genuine ``_call_scope`` path: per-call sessions, ``bind_tenant`` on each,
    concurrent overlapping transactions (a start barrier guarantees it). RLS
    must confine every worker to the bound tenant, the answer must complete,
    and the factory must have seen one runtime session + three DISTINCT scope
    sessions.
    """
    import asyncio

    from alembic import command

    from app.auth.principal import Principal
    from app.domain.entities import Role as EntityRole
    from app.domain.llm import StreamEvent, ToolCall
    from app.domain.retrieval import RetrievedPassage
    from app.realtime.backplane import InMemoryBackplane
    from app.services.chat_runtime import ChatRuntime

    tmp_db = worker_database_name(f"lumen_rls412c_{uuid.uuid4().hex[:12]}")
    app_role = f"lumen_rls412c_app_{uuid.uuid4().hex[:8]}"
    app_pw = "rls_test_pw"  # noqa: S105 — throwaway role in a throwaway DB
    admin_url = _swap_db(_PG_URL, "postgres")
    tmp_url = _swap_db(_PG_URL, tmp_db)
    parsed = urlparse(tmp_url)
    app_url = urlunparse(
        parsed._replace(netloc=f"{app_role}:{app_pw}@{parsed.hostname}:{parsed.port}")
    )

    admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{tmp_db}"'))
            create_role = (
                f'CREATE ROLE "{app_role}" LOGIN ' f"PASSWORD '{app_pw}' NOSUPERUSER NOBYPASSRLS"
            )
            await conn.execute(text(create_role))
    finally:
        await admin.dispose()

    orig = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = tmp_url
    from app.core.config import get_settings

    get_settings.cache_clear()
    engine = create_async_engine(tmp_url)
    app_engine = create_async_engine(app_url)
    try:
        await asyncio.to_thread(command.upgrade, _alembic_config(), "head")
        grant_tables = (
            "tenants",
            "users",
            "chat_sessions",
            "messages",
            "citations",
            "collections",
            "documents",
            "chunks",
            "grants",
            "tool_invocations",
            "tenant_tool_policy",
            "source_handles",
            "session_summaries",
            "audit_events",
            "llm_usage",
        )
        async with engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            for tbl in grant_tables:
                await conn.execute(
                    text(f'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {tbl} TO "{app_role}"')
                )

        tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
        user_a, user_b = uuid.uuid4(), uuid.uuid4()
        coll_a, coll_b = uuid.uuid4(), uuid.uuid4()
        doc_a, chunk_a = uuid.uuid4(), uuid.uuid4()
        doc_a_acl_denied, doc_a_acl_allowed = uuid.uuid4(), uuid.uuid4()
        doc_b, doc_b_acl = uuid.uuid4(), uuid.uuid4()
        chat_session_a = uuid.uuid4()
        fresh_acl_sync = datetime.now(UTC)
        owner_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        app_factory = async_sessionmaker(bind=app_engine, expire_on_commit=False)

        async with owner_factory() as sess:
            await bind_bypass(sess)
            for tid, uid, cid in ((tenant_a, user_a, coll_a), (tenant_b, user_b, coll_b)):
                await sess.execute(
                    text("INSERT INTO tenants (id, name) VALUES (:id, :name)"),
                    {"id": tid, "name": f"Tenant {tid}"},
                )
                await sess.execute(
                    text(
                        "INSERT INTO users (id, tenant_id, email, password_hash, roles) "
                        "VALUES (:id, :tid, :email, 'h', ARRAY['member'])"
                    ),
                    {"id": uid, "tid": tid, "email": f"u-{uid}@t.test"},
                )
                await sess.execute(
                    text(
                        "INSERT INTO collections (id, tenant_id, owner_id, name) "
                        "VALUES (:id, :tid, :oid, 'C')"
                    ),
                    {"id": cid, "tid": tid, "oid": uid},
                )
            await seed_rls_document(
                sess,
                doc_id=doc_a,
                tenant_id=tenant_a,
                owner_id=user_a,
                collection_id=coll_a,
                filename="taxes.pdf",
                storage_key=f"{tenant_a}/t",
                acl_enforced=False,
            )
            await seed_rls_document(
                sess,
                doc_id=doc_a_acl_denied,
                tenant_id=tenant_a,
                owner_id=user_a,
                collection_id=coll_a,
                filename="acl-denied.pdf",
                acl_enforced=True,
                acl_principals=[],
                acl_synced_at=fresh_acl_sync,
            )
            await seed_rls_document(
                sess,
                doc_id=doc_a_acl_allowed,
                tenant_id=tenant_a,
                owner_id=user_a,
                collection_id=coll_a,
                filename="acl-allowed.pdf",
                acl_enforced=True,
                acl_principals=[f"user:{user_a}"],
                acl_synced_at=fresh_acl_sync,
            )
            await seed_rls_document(
                sess,
                doc_id=doc_b,
                tenant_id=tenant_b,
                owner_id=user_b,
                collection_id=coll_b,
                filename="tenant-b-secret.pdf",
                acl_enforced=False,
            )
            await seed_rls_document(
                sess,
                doc_id=doc_b_acl,
                tenant_id=tenant_b,
                owner_id=user_b,
                collection_id=coll_b,
                filename="tenant-b-acl.pdf",
                acl_enforced=True,
                acl_principals=[f"user:{user_a}", "tenant"],
                acl_synced_at=fresh_acl_sync,
            )
            await sess.execute(
                text(
                    "INSERT INTO chunks (id, tenant_id, document_id, ord, text, char_start, "
                    "char_end) VALUES (:id, :tid, :did, 0, 'The deduction is $14,600.', 0, 25)"
                ),
                {"id": chunk_a, "tid": tenant_a, "did": doc_a},
            )
            await sess.execute(
                text(
                    "INSERT INTO chat_sessions (id, tenant_id, owner_id, model, title) "
                    "VALUES (:id, :tid, :oid, 'test/model', 'rls-412')"
                ),
                {"id": chat_session_a, "tid": tenant_a, "oid": user_a},
            )
            await sess.commit()

        from app.retrieval.permissions import AllowSet
        from app.retrieval.queries import _document_permitted

        allow_set_a = AllowSet(
            tenant_id=tenant_a,
            owner_ids=frozenset({user_a}),
            grant_principal_id=user_a,
            acl_principals=frozenset({f"user:{user_a}", "tenant"}),
        )

        # --- the probe retrieval: REAL SQL on whatever session it is given ----
        started = 0
        all_started = asyncio.Event()
        seen_sessions: list[object] = []

        class _SqlProbeRetrieval(UUIDDocumentResolver):
            def __init__(self, session: AsyncSession) -> None:
                self._session = session

            async def search_text(
                self,
                *,
                principal: object,
                query: str,
                k: int,
                collection_ids: object = None,
                document_ids: object = None,
            ) -> list[RetrievedPassage]:
                nonlocal started
                started += 1
                if started >= 3:
                    all_started.set()
                # Hold until all three scopes are live — the overlap is real.
                await asyncio.wait_for(all_started.wait(), timeout=10)
                rows = (
                    await self._session.execute(text("SELECT id, tenant_id FROM collections"))
                ).all()
                # RLS confinement inside the concurrent call scope: only the
                # bound tenant's rows are visible, predicate-free.
                assert {r[1] for r in rows} == {tenant_a}, "cross-tenant row leaked in scope"
                assert {r[0] for r in rows} == {coll_a}

                # INV-1 on documents: predicate-free SELECT sees ONLY tenant A's rows,
                # and direct fetches of tenant B's documents return no row (404-equivalent).
                doc_rows = (
                    await self._session.execute(text("SELECT id, tenant_id FROM documents"))
                ).all()
                assert {r[1] for r in doc_rows} == {tenant_a}, "cross-tenant doc leaked in scope"
                assert {r[0] for r in doc_rows} == {doc_a, doc_a_acl_denied, doc_a_acl_allowed}
                for foreign_doc_id in (doc_b, doc_b_acl):
                    direct = (
                        await self._session.execute(
                            text("SELECT id FROM documents WHERE id = :id"),
                            {"id": foreign_doc_id},
                        )
                    ).scalar_one_or_none()
                    assert direct is None, "cross-tenant direct fetch must return no row"

                # INV-2 across acl_enforced=false and acl_enforced=true under live RLS:
                # upload doc_a + fresh principal-matched doc_a_acl_allowed are visible;
                # ungranted doc_a_acl_denied (even though owned by user_a) and tenant B
                # documents (even with user_a in acl_principals) are excluded.
                permitted_ids = set(
                    (
                        await self._session.execute(
                            select(app.db.models.Document.id).where(
                                _document_permitted(allow_set_a)
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert permitted_ids == {doc_a, doc_a_acl_allowed}
                return [
                    RetrievedPassage(
                        chunk_id=chunk_a,
                        document_id=doc_a,
                        document_name="taxes.pdf",
                        ord=0,
                        text="The deduction is $14,600.",
                        char_start=0,
                        char_end=25,
                        score=0.9,
                    )
                ]

            async def search_documents(
                self, *, principal: object, name_or_query: str, k: int = 10
            ) -> list[object]:
                return []

            async def get_document(
                self, *, principal: object, document_id: object
            ) -> object | None:
                return None

        def retrieval_factory(session: AsyncSession) -> _SqlProbeRetrieval:
            seen_sessions.append(session)
            return _SqlProbeRetrieval(session)

        class _ThreeSearchGateway:
            async def stream_tools(
                self,
                messages: object,
                *,
                tools: object,
                model: object = None,
                tool_choice: object = None,
                api_key: object = None,
                api_base: object = None,
                tenant_id: object = None,
                user_id: object = None,
                session_id: object = None,
                max_tokens: object = None,
            ):  # noqa: ANN202 — async generator
                msgs = list(messages)  # type: ignore[arg-type]
                has_tool = any(getattr(m.role, "value", "") == "tool" for m in msgs)
                if tool_choice == "none" or has_tool:
                    yield StreamEvent(text="Grounded answer.")
                    yield StreamEvent(finish_reason="stop")
                else:
                    yield StreamEvent(
                        tool_calls=(
                            ToolCall(id="c1", name="search_text", arguments={"query": "q1"}),
                            ToolCall(id="c2", name="search_text", arguments={"query": "q2"}),
                            ToolCall(id="c3", name="search_text", arguments={"query": "q3"}),
                        ),
                        finish_reason="tool_calls",
                    )

        principal = Principal(user_id=user_a, tenant_id=tenant_a, roles=(EntityRole.MEMBER,))
        backplane = InMemoryBackplane()
        stream_id = uuid.uuid4().hex

        async def _drain() -> list[dict[str, object]]:
            return [env async for env in backplane.subscribe(stream_id)]

        consumer = asyncio.create_task(_drain())
        await asyncio.sleep(0)
        runtime = ChatRuntime(
            sessionmaker=app_factory,
            gateway=_ThreeSearchGateway(),  # type: ignore[arg-type]
            backplane=backplane,
            principal=principal,
            request_id="rls-412",
            source_ip="127.0.0.1",
            retrieval_factory=retrieval_factory,  # type: ignore[arg-type]
        )
        await runtime.run(
            stream_id=stream_id,
            session_id=chat_session_a,
            question="what is the deduction?",
            model="test/model",
            history=[],
            collection_ids=None,
        )
        envs = await asyncio.wait_for(consumer, timeout=10)

        assert envs[-1]["type"] == "done"
        assert started == 3  # all three scopes were live simultaneously
        results = [e for e in envs if e["type"] == "event" and e.get("name") == "tool_result"]
        assert len(results) == 3
        assert all(e["data"]["ok"] is True for e in results)  # type: ignore[index]
        # The factory saw the runtime session + three DISTINCT call scopes.
        assert len(seen_sessions) == 4
        assert len({id(s) for s in seen_sessions}) == 4
    finally:
        await engine.dispose()
        await app_engine.dispose()
        if orig is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = orig
        get_settings.cache_clear()
        admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{tmp_db}" WITH (FORCE)'))
                await conn.execute(text(f'DROP ROLE IF EXISTS "{app_role}"'))
        finally:
            await admin.dispose()
