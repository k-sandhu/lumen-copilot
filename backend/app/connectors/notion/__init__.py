"""Notion connector package (issue #1129, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Notion (ADR-0004): Notion REST API v1 + Notion OAuth 2.0 endpoints, plain
``httpx`` over the framework's guarded, host-pinned clients.
"""

from app.connectors.notion.connector import NotionConnector

CONNECTOR = NotionConnector

__all__ = ("CONNECTOR", "NotionConnector")
