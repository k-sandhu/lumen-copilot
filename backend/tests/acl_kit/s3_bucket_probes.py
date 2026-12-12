"""Cascade probes for ``s3_bucket`` — induce each ADR-0019 §3 cause in the REAL connector."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator, Sequence
from unittest import mock

import app.net.egress as net_egress
from app.connectors.base import ConnectorRun, SyncPage
from app.connectors.s3_bucket import CONNECTOR
from app.connectors.s3_bucket.connector import _CASCADE_REFETCH_BUDGET
from tests.test_s3_bucket_connector import (
    DEFAULT_CTX,
    FakeS3Server,
    _drain,
    _http_client,
    _source,
)

from .subject import CascadeProbe


@contextlib.contextmanager
def _guard_stubbed() -> Iterator[None]:
    with (
        mock.patch.object(net_egress, "resolve_safe_ip", lambda host: "52.216.10.20"),
        mock.patch.object(net_egress, "pin_url_to_ip", lambda url, ip: url),
    ):
        yield


def _cursor(objects: dict[str, dict[str, str]]) -> str:
    return json.dumps(
        {
            "v": 1,
            "provider": "s3",
            "bucket": "acme-docs",
            "prefixes": [""],
            "objects": objects,
            "policies": {
                "finance/.lumen-acl.json": {
                    "etag": "pol-v1",
                    "last_modified": "2026-07-18T10:00:00Z",
                }
            },
        }
    )


async def _replay(
    fake: FakeS3Server, prior_objects: dict[str, dict[str, str]]
) -> Sequence[SyncPage]:
    with _guard_stubbed():
        async with _http_client(fake) as http:
            return await _drain(
                CONNECTOR.fetch_changes(
                    _source(prefixes=[""]),
                    _cursor(prior_objects),
                    ConnectorRun(http=http, acl_context=DEFAULT_CTX),
                )
            )


def _put_updated_policy(fake: FakeS3Server) -> None:
    fake.put(
        "finance/.lumen-acl.json",
        json.dumps(
            {
                "grants": [
                    {
                        "type": "user",
                        "action": "s3:GetObject",
                        "email": "alice@acme.test",
                    }
                ]
            }
        ).encode("utf-8"),
        etag="pol-v2",
    )


async def _induce_enumeration_failure() -> Sequence[SyncPage]:
    """Prefix descendant listing for a changed policy manifest errors out."""
    fake = FakeS3Server()
    _put_updated_policy(fake)
    fake.put("finance/report.txt", b"Q3 report", etag="doc-1")
    fake.fail_prefix_listings.add("finance/")
    return await _replay(
        fake,
        {"finance/report.txt": {"etag": "doc-1", "last_modified": "2026-07-18T10:00:00Z"}},
    )


async def _induce_budget_exhaustion() -> Sequence[SyncPage]:
    """Changed prefix policy has more descendants than one run may re-examine."""
    fake = FakeS3Server()
    _put_updated_policy(fake)
    prior_objects: dict[str, dict[str, str]] = {}
    for index in range(_CASCADE_REFETCH_BUDGET + 1):
        key = f"finance/doc-{index:04d}.txt"
        fake.put(key, b"content", etag=f"doc-{index}")
        prior_objects[key] = {"etag": f"doc-{index}", "last_modified": "2026-07-18T10:00:00Z"}
    return await _replay(fake, prior_objects)


async def _induce_healthy_cascade() -> Sequence[SyncPage]:
    """Control: an in-budget, fully enumerable prefix policy cascade stays COMPLETE."""
    fake = FakeS3Server()
    _put_updated_policy(fake)
    fake.put("finance/report.txt", b"Q3 report", etag="doc-1")
    return await _replay(
        fake,
        {"finance/report.txt": {"etag": "doc-1", "last_modified": "2026-07-18T10:00:00Z"}},
    )


PROBES: dict[str, CascadeProbe] = {
    "enumeration_failure": CascadeProbe(
        id="enumeration_failure",
        why="prefix descendant listing for a changed .lumen-acl.json policy errors out",
        induce=_induce_enumeration_failure,
    ),
    "budget_exhausted": CascadeProbe(
        id="budget_exhausted",
        why="changed prefix policy governs more descendants than one run may re-examine",
        induce=_induce_budget_exhaustion,
    ),
    "healthy_cascade": CascadeProbe(
        id="healthy_cascade",
        why="control: an in-budget, fully enumerable prefix policy cascade stays complete",
        induce=_induce_healthy_cascade,
    ),
}

__all__ = ["PROBES"]
