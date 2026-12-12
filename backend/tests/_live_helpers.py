"""Worker-qualified names and opt-in guards for disposable PostgreSQL test databases."""

from __future__ import annotations

import os
import re
import socket
from urllib.parse import urlparse, urlunparse

# Offline-only synthetic DSN seeded by tests/conftest.py when the caller did not
# set DATABASE_URL. Live Postgres tests must never treat this placeholder as an
# opt-in target, even if an unrelated Postgres happens to listen on port 5432
# (issue #551).
SYNTHETIC_TEST_DATABASE_URL = "postgresql+asyncpg://test:test@localhost:5432/test"


def is_synthetic_test_database_url(url: str) -> bool:
    """Return True when ``url`` is empty or conftest's offline-only placeholder."""
    return not url or url == SYNTHETIC_TEST_DATABASE_URL


def postgres_live_skip_reason(url: str, *, tcp_timeout: float = 1.0) -> str | None:
    """Return a skip reason when live Postgres is not opted in or unreachable.

    Returns ``None`` once an explicit, non-placeholder ``DATABASE_URL`` is TCP-
    reachable: any subsequent authentication, migration, or fixture setup error
    must **fail** the test rather than silently downgrade to a skip (#551).
    """
    if is_synthetic_test_database_url(url):
        return (
            "DATABASE_URL is not explicitly configured (using conftest synthetic "
            "offline placeholder); live Postgres test skipped. Set DATABASE_URL to run live."
        )
    parsed = urlparse(url.replace("postgresql+asyncpg", "postgresql"))
    host = parsed.hostname or "localhost"
    port = parsed.port or 5432
    try:
        with socket.create_connection((host, port), timeout=tcp_timeout):
            return None
    except OSError:
        return (
            f"Postgres not reachable at {host}:{port}; "
            "live Postgres test skipped (offline-safe)."
        )


def worker_database_name(name: str, worker: str | None = None) -> str:
    worker = os.environ.get("PYTEST_XDIST_WORKER", "") if worker is None else worker
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
        raise ValueError("test database name must be a safe PostgreSQL identifier")
    if worker and not re.fullmatch(r"gw[0-9]+", worker):
        raise ValueError("unexpected xdist worker identifier")
    suffix = f"_{worker}" if worker else ""
    result = name if suffix and name.endswith(suffix) else name + suffix
    if len(result) > 63:
        raise ValueError("test database name exceeds PostgreSQL's identifier limit")
    return result


def worker_database_url(url: str) -> str:
    parsed = urlparse(url)
    name = parsed.path.removeprefix("/")
    return urlunparse(parsed._replace(path="/" + worker_database_name(name)))


def isolated_live_url(default: str, env_var: str = "DATABASE_URL") -> str:
    """Allow a caller-owned lumentest database; never select the app database."""
    supplied = os.environ.get(env_var, "")
    if supplied and urlparse(supplied).path.startswith("/lumentest_"):
        default = supplied
    if not urlparse(default).path.startswith("/lumentest_"):
        raise ValueError("live database must be explicitly disposable (lumentest_ prefix)")
    return worker_database_url(default)
