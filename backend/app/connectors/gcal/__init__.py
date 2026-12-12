"""Google Calendar connector package (Issue #1148, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Google Calendar (ADR-0004): Calendar REST API v3 + Google OAuth 2.0 endpoints,
plain httpx over the framework's guarded clients.
"""

from app.connectors.gcal.connector import GcalConnector

CONNECTOR = GcalConnector

__all__ = ("CONNECTOR", "GcalConnector")
