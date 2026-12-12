"""Zendesk connector package (Issue #1153, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Zendesk (ADR-0004): Zendesk REST v2 cursor-based incremental export API,
Help Center (Guide) API, and Zendesk OAuth 2.0 endpoints, plain httpx over
the framework's guarded clients.
"""

from app.connectors.zendesk.connector import ZendeskConnector

CONNECTOR = ZendeskConnector

__all__ = ("CONNECTOR", "ZendeskConnector")
