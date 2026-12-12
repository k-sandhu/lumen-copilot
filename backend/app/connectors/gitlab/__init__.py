"""GitLab connector package (Issue #1151, ADR-0019).

Auto-discovered by the registry via the module-level ``CONNECTOR`` sentinel
(ADR-0008 §3) — no registry edit. The single module boundary that talks to
GitLab (ADR-0004): GitLab REST v4 API + GitLab OAuth 2.0 endpoints, plain httpx
over the framework's guarded clients.
"""

from app.connectors.gitlab.connector import GitLabConnector

CONNECTOR = GitLabConnector

__all__ = ("CONNECTOR", "GitLabConnector")
