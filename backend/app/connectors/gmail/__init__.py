"""Gmail connector package (Issue #1147, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Google Gmail (ADR-0004): Gmail REST API v1 + Google OAuth 2.0 endpoints, plain
httpx over the framework's guarded clients.
"""

from app.connectors.gmail.connector import GmailConnector

CONNECTOR = GmailConnector

__all__ = ("CONNECTOR", "GmailConnector")
