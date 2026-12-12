"""Asana connector package (Issue #1157, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Asana (ADR-0004): Asana REST API v1.0 + Asana OAuth 2.0 endpoints, plain httpx
over the framework's guarded clients.
"""

from app.connectors.asana.connector import AsanaConnector

CONNECTOR = AsanaConnector

__all__ = ("CONNECTOR", "AsanaConnector")
