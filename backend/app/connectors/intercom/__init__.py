"""Intercom connector package (Issue #1159, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Intercom (ADR-0004): Intercom REST API v2.11 + Intercom OAuth 2.0 endpoints,
plain httpx over the framework's guarded clients.
"""

from app.connectors.intercom.connector import IntercomConnector

CONNECTOR = IntercomConnector

__all__ = ("CONNECTOR", "IntercomConnector")
