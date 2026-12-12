"""Microsoft OneDrive connector package (Issue #955, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Microsoft OneDrive / Microsoft Graph (ADR-0004): Microsoft Graph v1.0 REST API +
Microsoft Entra ID OAuth 2.0 endpoints, plain httpx over the framework's
guarded clients.
"""

from app.connectors.onedrive.connector import OneDriveConnector

CONNECTOR = OneDriveConnector

__all__ = ("CONNECTOR", "OneDriveConnector")
