"""Outlook Mail & Calendar connector package (Issue #957, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Microsoft Graph Outlook Mail & Calendar (ADR-0004): Microsoft Graph v1.0 REST
API + Microsoft Entra ID OAuth 2.0 endpoints, plain httpx over the framework's
guarded clients.
"""

from app.connectors.outlook.connector import OutlookConnector

CONNECTOR = OutlookConnector

__all__ = ("CONNECTOR", "OutlookConnector")
