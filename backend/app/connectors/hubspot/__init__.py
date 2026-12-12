"""HubSpot connector package (Issue #1154, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
HubSpot (ADR-0004): HubSpot CRM v3, Settings/Users/Teams v3, CMS Knowledge Base
v3, and HubSpot OAuth 2.0 endpoints, plain httpx over the framework's guarded
clients.
"""

from app.connectors.hubspot.connector import HubSpotConnector

CONNECTOR = HubSpotConnector

__all__ = ("CONNECTOR", "HubSpotConnector")
