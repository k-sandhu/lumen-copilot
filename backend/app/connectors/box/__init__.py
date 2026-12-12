"""Box connector package (Issue #1155, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to Box
(ADR-0004): Box Content API v2 + Box OAuth 2.0 endpoints, plain httpx over the
framework's guarded clients.
"""

from app.connectors.box.connector import BoxConnector

CONNECTOR = BoxConnector

__all__ = ("CONNECTOR", "BoxConnector")
