"""GitHub connector package (issue #1126, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
GitHub (ADR-0004): GitHub REST API + GitHub OAuth endpoints, plain httpx over
the framework's guarded clients.
"""

from app.connectors.github.connector import GitHubConnector

CONNECTOR = GitHubConnector

__all__ = ("CONNECTOR", "GitHubConnector")
