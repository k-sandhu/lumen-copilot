-- Lumen Copilot — idempotent least-privilege PostgreSQL runtime role bootstrap (#131).
--
-- Mounted into the Postgres container at:
--   /docker-entrypoint-initdb.d/01-init-app-role.sql
--
-- Why this exists (spec 0004 §2.1 & §2.4):
--   * Postgres row-level security (ENABLE + FORCE ROW LEVEL SECURITY, #17) is
--     bypassed by SUPERUSER / BYPASSRLS roles. The schema owner (`POSTGRES_USER`,
--     used ONLY by Alembic via `MIGRATION_DATABASE_URL`) is a superuser in local
--     Compose, so runtime API and Celery worker connections MUST use this
--     dedicated least-privilege `lumen_app` role (`DATABASE_URL`).
--   * `audit_events` is append-only tamper-evident (spec 0004 §2.4): `lumen_app`
--     receives `SELECT, INSERT` ONLY — NEVER `UPDATE`, `DELETE`, or `TRUNCATE`.
--   * `alembic_version` is migration-owned metadata: all privileges are revoked
--     from `lumen_app`.
--
-- Note: `/docker-entrypoint-initdb.d/` runs only on brand-new Postgres volumes,
-- before Alembic creates tables. `backend/docker-entrypoint.sh` also runs
-- `python -m app.db.role_bootstrap` right after `alembic upgrade head` so:
--   1. Existing local volumes receive the role and grants without a wipe;
--   2. Custom `DATABASE_URL` passwords stay synchronized;
--   3. `audit_events` / `alembic_version` restrictions are re-applied right
--      after migrations create those tables (overriding default table grants).

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'lumen_app') THEN
        CREATE ROLE "lumen_app"
            LOGIN
            NOSUPERUSER
            NOBYPASSRLS
            NOCREATEDB
            NOCREATEROLE
            NOREPLICATION
            PASSWORD 'lumen_app_local_dev';
    ELSE
        ALTER ROLE "lumen_app"
            LOGIN
            NOSUPERUSER
            NOBYPASSRLS
            NOCREATEDB
            NOCREATEROLE
            NOREPLICATION;
    END IF;
END
$$;

DO $$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO "lumen_app"', current_database());
END
$$;

REVOKE CREATE ON SCHEMA public FROM "lumen_app";
GRANT USAGE ON SCHEMA public TO "lumen_app";

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "lumen_app";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "lumen_app";

-- Future tables and sequences created by the owner/migration role inherit
-- least-privilege DML automatically.
DO $$
BEGIN
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "lumen_app"',
        current_user
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "lumen_app"',
        current_user
    );
END
$$;

-- Tamper-evidence (spec 0004 §2.4) and migration metadata isolation when this
-- script is re-run against an already-migrated database.
DO $$
BEGIN
    IF to_regclass('public.audit_events') IS NOT NULL THEN
        REVOKE ALL ON TABLE public.audit_events FROM "lumen_app";
        REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.audit_events FROM PUBLIC;
        GRANT SELECT, INSERT ON TABLE public.audit_events TO "lumen_app";
    END IF;
    IF to_regclass('public.alembic_version') IS NOT NULL THEN
        REVOKE ALL ON TABLE public.alembic_version FROM "lumen_app";
    END IF;
END
$$;
