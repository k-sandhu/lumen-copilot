"""Slack connector package (#1125, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
Slack (ADR-0004): Slack Web API + OAuth v2 + ``files.slack.com`` downloads over
plain ``httpx`` through the framework's guarded, authenticated client.
"""

from app.connectors.slack.connector import SlackConnector

CONNECTOR = SlackConnector

__all__ = ("CONNECTOR", "SlackConnector")
