"""ServiceNow connector package (Issue #1158, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
ServiceNow (ADR-0004): ServiceNow Table API + OAuth 2.0 endpoints, plain httpx
over the framework's guarded clients.
"""

from app.connectors.servicenow.connector import ServiceNowConnector

CONNECTOR = ServiceNowConnector

__all__ = ("CONNECTOR", "ServiceNowConnector")
