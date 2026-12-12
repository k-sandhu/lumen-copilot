"""Linear connector package (issue #1150, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Linear (ADR-0004): GraphQL API + Linear OAuth 2.0 endpoints, plain httpx over
the framework's guarded clients.
"""

from app.connectors.linear.connector import LinearConnector

CONNECTOR = LinearConnector

__all__ = ("CONNECTOR", "LinearConnector")
