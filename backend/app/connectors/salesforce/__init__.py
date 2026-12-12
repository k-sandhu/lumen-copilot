"""Salesforce connector package (Issue #1152, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Salesforce (ADR-0004): Salesforce REST/SOQL API + Salesforce OAuth 2.0
endpoints, plain httpx over the framework's guarded clients (no vendor SDK).
"""

from app.connectors.salesforce.connector import SalesforceConnector

CONNECTOR = SalesforceConnector

__all__ = ("CONNECTOR", "SalesforceConnector")
