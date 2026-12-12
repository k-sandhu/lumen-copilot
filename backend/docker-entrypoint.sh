#!/usr/bin/env bash
# Backend container entrypoint (ADR-0005, #131):
# 1. On the API container (RUN_MIGRATIONS=true), run Alembic migrations and
#    synchronize the least-privilege app role grants using the privileged owner
#    DSN (MIGRATION_DATABASE_URL).
# 2. Strip MIGRATION_DATABASE_URL from the environment so the long-running API
#    and Celery worker processes never carry owner/superuser DB credentials and
#    connect solely via DATABASE_URL (NOSUPERUSER NOBYPASSRLS).
set -euo pipefail

if [[ "${RUN_MIGRATIONS:-true}" == "true" ]]; then
  echo "[entrypoint] applying database migrations (alembic upgrade head)..."
  alembic upgrade head

  if [[ -n "${MIGRATION_DATABASE_URL:-}" ]]; then
    echo "[entrypoint] synchronizing least-privilege app DB role grants..."
    python -m app.db.role_bootstrap
  fi
fi

unset MIGRATION_DATABASE_URL

echo "[entrypoint] starting: $*"
exec "$@"
