"""Jira Cloud connector package (issue #1128, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Atlassian Jira Cloud (ADR-0004): Jira Cloud REST API v3 + Atlassian OAuth 2.0
(3LO), plain ``httpx`` over the framework's guarded clients.
"""

from app.connectors.jira.connector import JiraConnector

CONNECTOR = JiraConnector

__all__ = ("CONNECTOR", "JiraConnector")
