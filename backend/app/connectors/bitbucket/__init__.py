"""Bitbucket Cloud connector package (issue #1160, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Bitbucket Cloud (ADR-0004): Bitbucket REST API v2.0 + Bitbucket OAuth 2.0
endpoints, plain httpx over the framework's guarded clients.
"""

from app.connectors.bitbucket.connector import BitbucketConnector

CONNECTOR = BitbucketConnector

__all__ = ("BitbucketConnector", "CONNECTOR")
