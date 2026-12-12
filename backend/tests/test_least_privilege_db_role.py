"""Least-privilege PostgreSQL app role & RLS enforcement tests (#131).

Two layers, both offline-safe:

* **Offline contract & unit tests** — verify the idempotent SQL builder
  (:mod:`app.db.role_bootstrap`), the static Compose init script
  (``docker/postgres/init-app-role.sql``), ``Settings`` / Alembic DSN
  separation, connector-conformance classification, ``docker-entrypoint.sh``
  hygiene, and ``docker-compose.yml`` + ``.env.example`` wiring without needing
  a live database.
* **Live Postgres verification** (automatically skipped when Postgres is
  unreachable offline) — provisions a throwaway database, runs ``alembic upgrade
  head`` as the schema owner, runs :func:`apply_role_bootstrap`, and proves
  against real PostgreSQL that:
  - the runtime role has ``rolsuper=false, rolbypassrls=false, rolcreatedb=false,
    rolcreaterole=false``;
  - tenant RLS actually bites (fail-closed with no GUC, predicate-free SELECT
    confined to the bound tenant, cross-tenant INSERT rejected, ``bypass``
    sentinel works for login/seed discovery);
  - ``audit_events`` is strictly append-only (``SELECT``/``INSERT`` allowed;
    ``UPDATE``/``DELETE``/``TRUNCATE`` rejected with SQLSTATE ``42501``);
  - ``alembic_version`` is inaccessible to the runtime role;
  - ``ALTER DEFAULT PRIVILEGES`` automatically grants DML on future tables;
  - re-running bootstrap is idempotent and re-hardens drifted grants.
"""

from __future__ import annotations

import asyncio
import os
import re
import socket
import uuid
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import pytest
import yaml
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings, get_settings
from app.db.role_bootstrap import (
    RoleBootstrapSpec,
    RolePosture,
    apply_role_bootstrap,
    build_role_bootstrap_statements,
    spec_from_urls,
    verify_app_role_posture,
)
from app.db.tenant_context import bind_bypass, bind_tenant
from tests._live_helpers import worker_database_name
from tests.conformance.prohibitions import ALLOWED_DEPLOYMENT_CONFIG, FORBIDDEN_SETTINGS

_BACKEND_ROOT = Path(__file__).resolve().parent.parent
_REPO_ROOT = _BACKEND_ROOT.parent


# ---------------------------------------------------------------------------
# Offline unit & contract tests
# ---------------------------------------------------------------------------


def test_role_bootstrap_sql_enforces_nosuperuser_nobypassrls_and_least_privilege() -> None:
    spec = RoleBootstrapSpec(
        owner_role="lumen",
        app_role="lumen_app",
        database="lumen",
        app_password="lumen_app_local_dev",
    )
    statements = build_role_bootstrap_statements(spec)
    joined = "\n;\n".join(statements)

    role_stmt = statements[0]
    assert 'CREATE ROLE "lumen_app"' in role_stmt
    assert 'ALTER ROLE "lumen_app"' in role_stmt
    for required_flag in (
        "LOGIN",
        "NOSUPERUSER",
        "NOBYPASSRLS",
        "NOCREATEDB",
        "NOCREATEROLE",
        "NOREPLICATION",
    ):
        assert (
            role_stmt.count(required_flag) == 2
        ), f"both CREATE ROLE and ALTER ROLE must enforce {required_flag}"

    assert 'GRANT CONNECT ON DATABASE "lumen" TO "lumen_app"' in statements
    assert 'REVOKE CREATE ON SCHEMA "public" FROM "lumen_app"' in statements
    assert 'GRANT USAGE ON SCHEMA "public" TO "lumen_app"' in statements
    assert (
        'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA "public" TO "lumen_app"'
        in statements
    )
    assert 'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA "public" TO "lumen_app"' in statements
    assert (
        'ALTER DEFAULT PRIVILEGES FOR ROLE "lumen" IN SCHEMA "public" '
        'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "lumen_app"'
    ) in statements
    assert (
        'ALTER DEFAULT PRIVILEGES FOR ROLE "lumen" IN SCHEMA "public" '
        'GRANT USAGE, SELECT ON SEQUENCES TO "lumen_app"'
    ) in statements
    assert "GRANT ALL" not in joined


def test_role_bootstrap_sql_restricts_audit_events_to_append_only() -> None:
    spec = RoleBootstrapSpec(
        owner_role="lumen",
        app_role="lumen_app",
        database="lumen",
        app_password="pw",
    )
    statements = build_role_bootstrap_statements(spec)

    all_tables_idx = next(
        i for i, stmt in enumerate(statements) if "ON ALL TABLES IN SCHEMA" in stmt
    )
    audit_idx = next(i for i, stmt in enumerate(statements) if "audit_events" in stmt)
    alembic_idx = next(i for i, stmt in enumerate(statements) if "alembic_version" in stmt)

    # Narrowing revokes MUST run AFTER the broad ON ALL TABLES grant.
    assert audit_idx > all_tables_idx
    assert alembic_idx > all_tables_idx

    audit_stmt = statements[audit_idx]
    assert 'REVOKE ALL ON TABLE "public"."audit_events" FROM "lumen_app"' in audit_stmt
    assert 'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE "public"."audit_events" FROM PUBLIC' in (
        audit_stmt
    )
    assert 'GRANT SELECT, INSERT ON TABLE "public"."audit_events" TO "lumen_app"' in audit_stmt
    assert "GRANT SELECT, INSERT, UPDATE" not in audit_stmt
    assert "GRANT DELETE" not in audit_stmt
    assert "GRANT TRUNCATE" not in audit_stmt

    alembic_stmt = statements[alembic_idx]
    assert 'REVOKE ALL ON TABLE "public"."alembic_version" FROM "lumen_app"' in alembic_stmt
    assert "GRANT " not in alembic_stmt


def test_role_bootstrap_sql_password_escaping_and_optional_password() -> None:
    with_quote = RoleBootstrapSpec(
        owner_role="lumen",
        app_role="lumen_app",
        database="lumen",
        app_password="p'ass'word",
    )
    role_stmt = build_role_bootstrap_statements(with_quote)[0]
    assert "PASSWORD 'p''ass''word'" in role_stmt

    no_pw = RoleBootstrapSpec(
        owner_role="lumen",
        app_role="lumen_app",
        database="lumen",
        app_password=None,
    )
    no_pw_stmt = build_role_bootstrap_statements(no_pw)[0]
    assert "PASSWORD" not in no_pw_stmt


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        (
            {"owner_role": "lumen", "app_role": "lumen", "database": "lumen"},
            "must be distinct",
        ),
        (
            {"owner_role": "lumen; DROP TABLE users--", "app_role": "lumen_app", "database": "db"},
            "Invalid PostgreSQL identifier",
        ),
        (
            {"owner_role": "lumen", "app_role": "LumenApp", "database": "db"},
            "Invalid PostgreSQL identifier",
        ),
        (
            {"owner_role": "lumen", "app_role": "lumen_app", "database": "1bad"},
            "Invalid PostgreSQL identifier",
        ),
        (
            {"owner_role": "lumen", "app_role": "lumen_app", "database": "db", "schema": "a.b"},
            "Invalid PostgreSQL identifier",
        ),
    ],
)
def test_role_bootstrap_spec_rejects_unsafe_inputs(kwargs: dict[str, str], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        RoleBootstrapSpec(**kwargs)


def test_spec_from_urls_parses_and_validates_dsn_separation() -> None:
    spec = spec_from_urls(
        migration_database_url="postgresql+asyncpg://lumen:owner_pw@postgres:5432/lumen",
        app_database_url="postgresql+asyncpg://lumen_app:app%27pw@postgres:5432/lumen",
    )
    assert spec == RoleBootstrapSpec(
        owner_role="lumen",
        app_role="lumen_app",
        database="lumen",
        app_password="app'pw",
        schema="public",
    )

    with pytest.raises(ValueError, match="must be distinct"):
        spec_from_urls(
            migration_database_url="postgresql+asyncpg://lumen:pw@postgres:5432/lumen",
            app_database_url="postgresql+asyncpg://lumen:pw@postgres:5432/lumen",
        )

    with pytest.raises(ValueError, match="must match"):
        spec_from_urls(
            migration_database_url="postgresql+asyncpg://lumen:pw@postgres:5432/db_a",
            app_database_url="postgresql+asyncpg://lumen_app:pw@postgres:5432/db_b",
        )

    with pytest.raises(ValueError, match="must be a PostgreSQL URL"):
        spec_from_urls(
            migration_database_url="sqlite+aiosqlite:///tmp.db",
            app_database_url="postgresql+asyncpg://lumen_app:pw@postgres:5432/lumen",
        )

    with pytest.raises(ValueError, match="must specify a PostgreSQL username"):
        spec_from_urls(
            migration_database_url="postgresql+asyncpg://postgres:5432/lumen",
            app_database_url="postgresql+asyncpg://lumen_app:pw@postgres:5432/lumen",
        )


def test_role_posture_least_privilege_predicate() -> None:
    base = RolePosture(
        role_name="lumen_app",
        is_superuser=False,
        bypass_rls=False,
        can_create_db=False,
        can_create_role=False,
        audit_can_select=True,
        audit_can_insert=True,
        audit_can_update=False,
        audit_can_delete=False,
        audit_can_truncate=False,
    )
    assert base.is_least_privilege is True

    # Flipping any single security control breaks least-privilege posture.
    for field_name, bad_value in (
        ("is_superuser", True),
        ("bypass_rls", True),
        ("can_create_db", True),
        ("can_create_role", True),
        ("audit_can_select", False),
        ("audit_can_insert", False),
        ("audit_can_update", True),
        ("audit_can_delete", True),
        ("audit_can_truncate", True),
    ):
        broken = replace(base, **{field_name: bad_value})
        assert broken.is_least_privilege is False, f"{field_name}={bad_value} must fail posture"


def test_init_app_role_sql_file_enforces_rls_role_and_audit_tamper_evidence() -> None:
    sql_path = _REPO_ROOT / "docker" / "postgres" / "init-app-role.sql"
    assert sql_path.is_file(), f"missing Postgres init script: {sql_path}"
    sql = sql_path.read_text(encoding="utf-8")

    for required in (
        'CREATE ROLE "lumen_app"',
        'ALTER ROLE "lumen_app"',
        "NOSUPERUSER",
        "NOBYPASSRLS",
        "NOCREATEDB",
        "NOCREATEROLE",
        "NOREPLICATION",
        'REVOKE CREATE ON SCHEMA public FROM "lumen_app"',
        'GRANT USAGE ON SCHEMA public TO "lumen_app"',
        'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "lumen_app"',
        'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "lumen_app"',
        (
            "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public "
            "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES"
        ),
        "ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES",
        'REVOKE ALL ON TABLE public.audit_events FROM "lumen_app"',
        "REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.audit_events FROM PUBLIC",
        'GRANT SELECT, INSERT ON TABLE public.audit_events TO "lumen_app"',
        'REVOKE ALL ON TABLE public.alembic_version FROM "lumen_app"',
    ):
        assert required in sql, f"init-app-role.sql missing required clause: {required}"


def test_settings_migration_database_url_fallback_and_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Connector conformance: migration_database_url holds owner credentials and
    # MUST be classified forbidden, never allowed deployment config.
    assert "migration_database_url" in FORBIDDEN_SETTINGS
    assert "migration_database_url" not in ALLOWED_DEPLOYMENT_CONFIG

    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    s_unset = Settings()
    assert s_unset.migration_database_url is None
    assert s_unset.effective_migration_database_url == s_unset.database_url

    monkeypatch.setenv("MIGRATION_DATABASE_URL", "   ")
    s_blank = Settings()
    assert s_blank.migration_database_url is None
    assert s_blank.effective_migration_database_url == s_blank.database_url

    owner_url = "postgresql+asyncpg://lumen:owner_secret@postgres:5432/lumen"
    monkeypatch.setenv("MIGRATION_DATABASE_URL", owner_url)
    s_set = Settings()
    assert s_set.migration_database_url == owner_url
    assert s_set.effective_migration_database_url == owner_url
    assert owner_url not in repr(s_set)


def test_alembic_env_uses_effective_migration_database_url() -> None:
    env_py = (_BACKEND_ROOT / "alembic" / "env.py").read_text(encoding="utf-8")
    assert "effective_migration_database_url" in env_py
    assert 'replace("%", "%%")' in env_py


def test_docker_compose_env_example_and_entrypoint_wiring() -> None:
    # 1. .env.example separates runtime app role from owner migration role.
    env_text = (_REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    env_vars: dict[str, str] = {}
    for line in env_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, val = stripped.partition("=")
        env_vars[key.strip()] = val.strip()

    assert env_vars["POSTGRES_USER"] == "lumen"
    assert env_vars["POSTGRES_APP_USER"] == "lumen_app"
    assert env_vars["POSTGRES_APP_PASSWORD"]

    app_url = make_url(env_vars["DATABASE_URL"])
    mig_url = make_url(env_vars["MIGRATION_DATABASE_URL"])
    assert app_url.username == "lumen_app"
    assert mig_url.username == "lumen"
    assert app_url.username != mig_url.username
    assert app_url.database == mig_url.database == env_vars["POSTGRES_DB"]

    # 2. docker-compose.yml mounts init-app-role.sql into Postgres and isolates
    #    workers/beat from migrations and owner credentials.
    compose = yaml.safe_load((_REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    pg_volumes = compose["services"]["postgres"]["volumes"]
    assert any(
        "docker/postgres/init-app-role.sql:/docker-entrypoint-initdb.d/" in str(vol)
        for vol in pg_volumes
    ), f"postgres service must mount init-app-role.sql (got {pg_volumes!r})"

    for worker_service in ("worker", "media-worker", "beat"):
        env = compose["services"][worker_service]["environment"]
        assert env.get("RUN_MIGRATIONS") == "false", f"{worker_service} must disable RUN_MIGRATIONS"
        assert (
            env.get("MIGRATION_DATABASE_URL") == ""
        ), f"{worker_service} must clear MIGRATION_DATABASE_URL"

    # 3. backend/docker-entrypoint.sh keeps LF line endings, runs migrations +
    #    role bootstrap, and unsets MIGRATION_DATABASE_URL before exec.
    entrypoint_path = _BACKEND_ROOT / "docker-entrypoint.sh"
    raw = entrypoint_path.read_bytes()
    assert b"\r\n" not in raw, "docker-entrypoint.sh must use LF line endings for Linux containers"
    entrypoint = raw.decode("utf-8")
    assert "alembic upgrade head" in entrypoint
    assert "python -m app.db.role_bootstrap" in entrypoint
    assert "RUN_MIGRATIONS" in entrypoint
    unset_pos = entrypoint.index("unset MIGRATION_DATABASE_URL")
    exec_pos = entrypoint.index('exec "$@"')
    assert unset_pos < exec_pos
    assert re.search(r"alembic upgrade head[\s\S]+python -m app\.db\.role_bootstrap", entrypoint)


# ---------------------------------------------------------------------------
# Live Postgres verification (skipped automatically when Postgres is offline)
# ---------------------------------------------------------------------------

_PG_OWNER_URL = os.environ.get(
    "MIGRATION_DATABASE_URL",
    os.environ.get(
        "DATABASE_URL", "postgresql+asyncpg://lumen:lumen_local_dev@localhost:47182/lumen"
    ),
)


def _pg_reachable(url: str) -> bool:
    parsed = urlparse(url.replace("postgresql+asyncpg", "postgresql"))
    host = parsed.hostname or "localhost"
    port = parsed.port or 5432
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def _swap_db(url: str, dbname: str) -> str:
    return urlunparse(urlparse(url)._replace(path=f"/{dbname}"))


_live = pytest.mark.skipif(
    not _pg_reachable(_PG_OWNER_URL),
    reason=f"Postgres not reachable for {_PG_OWNER_URL}; live role test skipped (offline-safe).",
)


def _alembic_config(url: str):  # type: ignore[no-untyped-def]
    from alembic.config import Config

    cfg = Config(str(_BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_BACKEND_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


@pytest.mark.live
@_live
async def test_live_bootstrap_enforces_rls_and_append_only_audit_events_on_postgres() -> None:
    """End-to-end Postgres proof of #131 against a disposable database."""
    from alembic import command

    tmp_db = worker_database_name(f"lumen_role131_{uuid.uuid4().hex[:10]}")
    app_role = f"lumen_app131_{uuid.uuid4().hex[:8]}"
    app_pw = "rls_role131_pw"  # noqa: S105 — throwaway password for throwaway role
    admin_url = _swap_db(_PG_OWNER_URL, "postgres")
    owner_url = _swap_db(_PG_OWNER_URL, tmp_db)
    parsed = urlparse(owner_url)
    app_url = urlunparse(
        parsed._replace(netloc=f"{app_role}:{app_pw}@{parsed.hostname}:{parsed.port}")
    )

    admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{tmp_db}"'))
    finally:
        await admin.dispose()

    owner_engine = create_async_engine(owner_url)
    app_engine = create_async_engine(app_url)
    try:
        # 1. Run all Alembic migrations as the schema owner.
        await asyncio.to_thread(command.upgrade, _alembic_config(owner_url), "head")

        # 2. Provision and harden the runtime app role using role_bootstrap.
        spec = spec_from_urls(migration_database_url=owner_url, app_database_url=app_url)
        await apply_role_bootstrap(spec, migration_database_url=owner_url)

        # 3. Verify live role posture from pg_roles + has_table_privilege.
        posture = await verify_app_role_posture(app_url)
        assert posture.role_name == app_role
        assert posture.is_least_privilege is True

        # 4. Seed two tenants as the app role under bind_bypass (proves login/seed path works).
        tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
        user_a, user_b = uuid.uuid4(), uuid.uuid4()
        coll_a, coll_b = uuid.uuid4(), uuid.uuid4()
        audit_a = uuid.uuid4()
        app_factory = async_sessionmaker(bind=app_engine, expire_on_commit=False)

        async with app_factory() as sess:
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

        # 5. RLS actually bites on the runtime app role.
        async with app_factory() as sess:
            # Fail closed with no GUC.
            assert (await sess.execute(text("SELECT id FROM collections"))).scalars().all() == []

        async with app_factory() as sess:
            await bind_tenant(sess, tenant_a)
            # Predicate-free SELECT sees ONLY tenant A.
            rows = (await sess.execute(text("SELECT id FROM collections"))).scalars().all()
            assert rows == [coll_a]

            # Cross-tenant INSERT rejected by WITH CHECK (42501).
            with pytest.raises(DBAPIError) as denied_write:
                async with sess.begin_nested():
                    await sess.execute(
                        text(
                            "INSERT INTO collections (id, tenant_id, owner_id, name) "
                            "VALUES (:id, :tid, :oid, 'X')"
                        ),
                        {"id": uuid.uuid4(), "tid": tenant_b, "oid": user_b},
                    )
            assert getattr(denied_write.value.orig, "sqlstate", None) == "42501"

            # 6. audit_events is append-only (SELECT/INSERT ok; UPDATE/DELETE/TRUNCATE denied).
            await sess.execute(
                text(
                    "INSERT INTO audit_events "
                    "(id, tenant_id, actor_id, action, resource_type, "
                    "outcome, source_origin, metadata) "
                    "VALUES (:id, :tid, :aid, 'auth.login', 'user', "
                    "'allowed', 'system', '{}'::jsonb)"
                ),
                {"id": audit_a, "tid": tenant_a, "aid": user_a},
            )
            found = (
                await sess.execute(
                    text("SELECT id FROM audit_events WHERE id = :id"), {"id": audit_a}
                )
            ).scalar_one()
            assert found == audit_a

            for forbidden_sql in (
                "UPDATE audit_events SET outcome = 'denied' WHERE id = :id",
                "DELETE FROM audit_events WHERE id = :id",
                "TRUNCATE TABLE audit_events",
            ):
                with pytest.raises(DBAPIError) as denied_audit:
                    async with sess.begin_nested():
                        await sess.execute(text(forbidden_sql), {"id": audit_a})
                assert getattr(denied_audit.value.orig, "sqlstate", None) == "42501"

            # 7. alembic_version is completely inaccessible to the runtime role.
            with pytest.raises(DBAPIError) as denied_alembic:
                async with sess.begin_nested():
                    await sess.execute(text("SELECT version_num FROM alembic_version"))
            assert getattr(denied_alembic.value.orig, "sqlstate", None) == "42501"
            await sess.commit()

        # 8. ALTER DEFAULT PRIVILEGES automatically grants DML on future owner-created tables.
        async with owner_engine.begin() as conn:
            await conn.execute(text("CREATE TABLE future_app_table (id INT PRIMARY KEY)"))
        async with app_factory() as sess:
            await sess.execute(text("INSERT INTO future_app_table (id) VALUES (1)"))
            assert (await sess.execute(text("SELECT id FROM future_app_table"))).scalar_one() == 1
            await sess.commit()

        # 9. Idempotency & re-hardening: drift on audit_events is closed on re-run.
        async with owner_engine.begin() as conn:
            await conn.execute(text(f'GRANT UPDATE, DELETE ON TABLE audit_events TO "{app_role}"'))
        assert (await verify_app_role_posture(app_url)).is_least_privilege is False
        await apply_role_bootstrap(spec, migration_database_url=owner_url)
        assert (await verify_app_role_posture(app_url)).is_least_privilege is True
    finally:
        await owner_engine.dispose()
        await app_engine.dispose()
        get_settings.cache_clear()
        admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{tmp_db}" WITH (FORCE)'))
                await conn.execute(text(f'DROP ROLE IF EXISTS "{app_role}"'))
        finally:
            await admin.dispose()
