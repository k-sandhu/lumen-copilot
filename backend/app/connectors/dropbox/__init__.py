"""Dropbox Business connector package (issue #1156, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Dropbox (ADR-0004): Dropbox HTTP API v2 + Dropbox OAuth 2.0 endpoints, plain
httpx over the framework's guarded clients.
"""

from app.connectors.dropbox.connector import DropboxConnector

CONNECTOR = DropboxConnector

__all__ = ("CONNECTOR", "DropboxConnector")
