"""Confluence Cloud connector package (Issue #1127, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Atlassian Confluence Cloud (ADR-0004): Confluence Cloud REST API + Atlassian
OAuth 2.0 (3LO) endpoints, plain httpx over the framework's guarded clients.
"""

from app.connectors.confluence.connector import ConfluenceConnector

CONNECTOR = ConfluenceConnector

__all__ = ("CONNECTOR", "ConfluenceConnector")
