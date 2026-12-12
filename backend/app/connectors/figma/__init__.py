"""Figma connector package (Issue #1162, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Figma (ADR-0004): Figma REST v1 API + Figma OAuth 2.0 endpoints, plain httpx
over the framework's guarded clients.
"""

from app.connectors.figma.connector import FigmaConnector

CONNECTOR = FigmaConnector

__all__ = ("CONNECTOR", "FigmaConnector")
