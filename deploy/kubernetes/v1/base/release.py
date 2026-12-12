"""Run from the backend image with its locked dependencies and /app on sys.path."""

from __future__ import annotations

import asyncio
import os
import sys
from urllib.parse import parse_qs, urlsplit

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from redis import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

sys.path.insert(0, "/app")

LOCK = 177_997_034
REDIS_KEYS = ("REDIS_URL", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND")
REDIS_TLS = {"ssl_cert_reqs": ["required"], "ssl_check_hostname": ["true"]}
REQUIRED_RUNTIME_KEYS = (
    "DATABASE_URL",
    *REDIS_KEYS,
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
    "OPENSEARCH_USERNAME",
    "OPENSEARCH_PASSWORD",
    "OPENROUTER_API_KEY",
    "JWT_SECRET",
    "SECRETS_ENCRYPTION_KEY",
    "CHAT_PROMPT_CACHE_SCOPE_SECRET",
    "GDRIVE_OAUTH_CLIENT_ID",
    "GDRIVE_OAUTH_CLIENT_SECRET",
)


class ReleaseRejected(RuntimeError):
    """A release gate emitted a fixed, credential-free error."""


def valid_dsn(name: str, scheme: str, options: dict[str, list[str]]) -> str:
    value = os.environ.get(name, "")
    url = urlsplit(value)
    query = parse_qs(url.query, keep_blank_values=True)
    if (
        url.scheme != scheme
        or not url.hostname
        or not url.username
        or not url.password
        or any(query.get(key) != expected for key, expected in options.items())
    ):
        raise ReleaseRejected(f"{name} must select the qualified TLS service")
    return value


class MigrationConfig(Config):
    def set_main_option(self, name: str, value: str) -> None:
        # Alembic env.py reads the URL from Settings. Escape percent-encoded
        # URL components at the ConfigParser boundary, after Settings reads it.
        super().set_main_option(
            name, value.replace("%", "%%") if name == "sqlalchemy.url" else value
        )


def migrate(database_url: str) -> None:
    # Alembic validates the whole Settings object although it only uses the
    # database URL. Give this process syntactic fillers for required fields.
    # The Job has only the migration credential and database network access.
    os.environ.update(
        ENVIRONMENT="local",
        DATABASE_URL=database_url,
        REDIS_URL="redis://unused.invalid",
        CELERY_BROKER_URL="redis://unused.invalid",
        CELERY_RESULT_BACKEND="redis://unused.invalid",
        S3_ENDPOINT_URL="https://unused.invalid",
        S3_ACCESS_KEY="unused",
        S3_SECRET_KEY="unused",
        S3_BUCKET="unused",
    )
    command.upgrade(MigrationConfig("/app/alembic.ini"), "head")


async def check_database(database_url: str, run_migration: bool) -> None:
    cfg = Config("/app/alembic.ini")
    expected = set(ScriptDirectory.from_config(cfg).get_heads())
    if not expected:
        raise ReleaseRejected("image contains no schema head")

    engine = create_async_engine(
        database_url,
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={"timeout": 10},
    )
    try:
        async with engine.connect() as connection:
            if run_migration:
                lock = await connection.scalar(
                    text("SELECT pg_try_advisory_lock(:lock)"), {"lock": LOCK}
                )
                if not lock:
                    raise ReleaseRejected("another release is migrating this database")
                # End the implicit transaction before running Alembic on a
                # separate connection. The lock lives on this pinned session.
                await connection.commit()
                await asyncio.to_thread(migrate, database_url)
            versions = set(
                (await connection.scalars(text("SELECT version_num FROM alembic_version"))).all()
            )
            if versions != expected:
                raise ReleaseRejected("database schema does not match the image")
    finally:
        await engine.dispose()


def main(mode: str) -> None:
    if mode == "broker-ready":
        os.kill(1, 0)
        broker = valid_dsn("CELERY_BROKER_URL", "rediss", REDIS_TLS)
        with Redis.from_url(broker, socket_connect_timeout=2, socket_timeout=2) as client:
            if not client.ping():
                raise ReleaseRejected("broker did not return PONG")
        return

    run_migration = mode == "migrate"
    if mode == "check":
        missing = [key for key in REQUIRED_RUNTIME_KEYS if not os.environ.get(key, "").strip()]
        if missing:
            raise ReleaseRejected("empty runtime configuration keys: " + ", ".join(missing))
        for key in REDIS_KEYS:
            valid_dsn(key, "rediss", REDIS_TLS)
    elif not run_migration:
        raise ReleaseRejected("unsupported release operation")
    database_key = "MIGRATION_DATABASE_URL" if run_migration else "DATABASE_URL"
    database_url = valid_dsn(database_key, "postgresql+asyncpg", {"ssl": ["verify-full"]})
    asyncio.run(check_database(database_url, run_migration))


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as error:
        # Provider exceptions can embed connection or SQL data. Only safe,
        # fixed rejection messages built above are exposed to pod logs.
        message = str(error) if isinstance(error, ReleaseRejected) else type(error).__name__
        print(f"release check failed ({message})", file=sys.stderr)
        sys.exit(1)
