"""Thin Linear GraphQL helpers — plain httpx, no vendor SDK (ADR-0019 §4).

Every function sends GraphQL POST requests over the **framework-supplied
guarded client** (``run.http`` — already authenticated, host-pinned to
``api.linear.app``) and returns plain dict projections of the GraphQL responses.
Nothing vendor-typed leaves this module's callers (ADR-0004).

Fault posture:

* **429 / Retry-After** — bounded backoff (Linear's rate limit), never in the
  request path (connectors run only inside the Celery sync task);
* **HTTP 410 or GraphQL ``CURSOR_EXPIRED``** — raised as the typed
  :class:`~app.connectors.base.CursorExpiredError` the framework maps to a
  cursor-clear + full resync (ADR-0019 §3);
* **any other HTTP >= 400, GraphQL errors, or malformed JSON** — a typed,
  vendor-free :class:`~app.connectors.base.ConnectorError` (never leaking raw
  vendor error bodies).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Linear GraphQL endpoint (pinned host: api.linear.app).
API_URL = "https://api.linear.app/graphql"

# Bounded 429 handling: attempts and ceiling on server-suggested wait.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Page sizes for GraphQL Relay connections.
_PAGE_SIZE = 50
_MEMBER_PAGE_SIZE = 100
_COMMENT_PAGE_SIZE = 100

_VIEWER_QUERY = """
query Viewer {
  viewer {
    id
    email
    name
  }
}
"""

_TEAMS_QUERY = """
query Teams($first: Int!, $after: String) {
  teams(first: $first, after: $after, includeArchived: true) {
    nodes {
      id
      key
      name
      description
      private
      archivedAt
      updatedAt
      members(first: 100) {
        nodes {
          id
          email
          active
          admin
        }
        pageInfo {
          hasNextPage
          endCursor
        }
      }
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}
"""

_TEAM_MEMBERS_QUERY = """
query TeamMembers($teamId: String!, $first: Int!, $after: String) {
  team(id: $teamId) {
    id
    members(first: $first, after: $after) {
      nodes {
        id
        email
        active
        admin
      }
      pageInfo {
        hasNextPage
        endCursor
      }
    }
  }
}
"""

_PROJECTS_QUERY = """
query Projects($first: Int!, $after: String, $filter: ProjectFilter) {
  projects(first: $first, after: $after, filter: $filter, includeArchived: true) {
    nodes {
      id
      name
      slugId
      description
      state
      url
      startDate
      targetDate
      updatedAt
      archivedAt
      trashed
      teams {
        nodes {
          id
          key
          name
          private
        }
      }
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}
"""

_CYCLES_QUERY = """
query Cycles($first: Int!, $after: String, $filter: CycleFilter) {
  cycles(first: $first, after: $after, filter: $filter, includeArchived: true) {
    nodes {
      id
      number
      name
      description
      startsAt
      endsAt
      completedAt
      updatedAt
      archivedAt
      team {
        id
        key
        name
        private
      }
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}
"""

_ISSUES_QUERY = """
query Issues($first: Int!, $after: String, $filter: IssueFilter) {
  issues(first: $first, after: $after, filter: $filter, includeArchived: true) {
    nodes {
      id
      identifier
      title
      description
      url
      priority
      priorityLabel
      createdAt
      updatedAt
      archivedAt
      trashed
      state {
        name
        type
      }
      assignee {
        id
        name
        email
      }
      creator {
        id
        name
        email
      }
      team {
        id
        key
        name
        private
      }
      project {
        id
        name
        url
      }
      cycle {
        id
        number
        name
      }
      labels {
        nodes {
          name
        }
      }
      comments(first: 100) {
        nodes {
          id
          body
          url
          createdAt
          updatedAt
          archivedAt
          user {
            id
            name
            email
          }
        }
        pageInfo {
          hasNextPage
          endCursor
        }
      }
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}
"""

_ISSUE_COMMENTS_QUERY = """
query IssueComments($issueId: String!, $first: Int!, $after: String) {
  issue(id: $issueId) {
    id
    comments(first: $first, after: $after) {
      nodes {
        id
        body
        url
        createdAt
        updatedAt
        archivedAt
        user {
          id
          name
          email
        }
      }
      pageInfo {
        hasNextPage
        endCursor
      }
    }
  }
}
"""

_COMMENTS_QUERY = """
query Comments($first: Int!, $after: String, $filter: CommentFilter) {
  comments(first: $first, after: $after, filter: $filter, includeArchived: true) {
    nodes {
      id
      body
      url
      createdAt
      updatedAt
      archivedAt
      user {
        id
        name
        email
      }
      issue {
        id
        identifier
        title
        url
        archivedAt
        trashed
        team {
          id
          key
          name
          private
        }
      }
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}
"""


def _retry_after_seconds(response: httpx.Response) -> float:
    raw = response.headers.get("Retry-After", "1")
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 1.0
    return max(0.0, min(seconds, _MAX_RETRY_AFTER_SECONDS))


def _is_cursor_expired_graphql_error(errors: list[object]) -> bool:
    for err in errors:
        if not isinstance(err, Mapping):
            continue
        extensions = err.get("extensions")
        if isinstance(extensions, Mapping):
            code = extensions.get("code")
            if isinstance(code, str) and code.upper() in {"CURSOR_EXPIRED", "INVALID_CURSOR"}:
                return True
    return False


async def graphql_request(
    http: httpx.AsyncClient,
    query: str,
    *,
    variables: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """Send one guarded GraphQL POST with bounded 429 backoff; typed errors only."""
    body: dict[str, object] = {"query": query}
    if variables is not None:
        body["variables"] = dict(variables)
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.post(API_URL, json=body)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"linear api unreachable: {type(exc).__name__}",
                code="linear_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("linear sync cursor expired (HTTP 410)")
        if response.status_code >= 400:
            raise ConnectorError(
                f"linear api returned {response.status_code}",
                code="linear_api_error",
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise ConnectorError(
                "linear api returned a non-JSON body",
                code="linear_api_error",
            ) from exc
        if not isinstance(payload, dict):
            raise ConnectorError(
                "linear api returned an unexpected shape",
                code="linear_api_error",
            )
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            if _is_cursor_expired_graphql_error(errors):
                raise CursorExpiredError("linear rejected incremental cursor")
            raise ConnectorError("linear graphql query failed", code="linear_api_error")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ConnectorError("linear api returned no data", code="linear_api_error")
        return data
    raise ConnectorError(f"linear api returned {last_status}", code="linear_rate_limited")


def _extract_connection(
    container: Mapping[str, Any] | None,
    field: str,
) -> tuple[list[dict[str, Any]], str | None]:
    """Extract ``(nodes, next_cursor)`` from a Relay connection dict."""
    if not isinstance(container, Mapping):
        return [], None
    conn = container.get(field)
    if not isinstance(conn, Mapping):
        return [], None
    raw_nodes = conn.get("nodes")
    nodes = (
        [dict(n) for n in raw_nodes if isinstance(n, Mapping)]
        if isinstance(raw_nodes, list)
        else []
    )
    page_info = conn.get("pageInfo")
    next_cursor: str | None = None
    if isinstance(page_info, Mapping) and page_info.get("hasNextPage") is True:
        end = page_info.get("endCursor")
        if isinstance(end, str) and end:
            next_cursor = end
    return nodes, next_cursor


async def fetch_viewer_email(http: httpx.AsyncClient) -> str | None:
    """The authenticated Linear user's email (``viewer`` query), or ``None``."""
    data = await graphql_request(http, _VIEWER_QUERY)
    viewer = data.get("viewer")
    if not isinstance(viewer, Mapping):
        return None
    email = viewer.get("email")
    return email if isinstance(email, str) and email else None


async def list_team_members(
    http: httpx.AsyncClient,
    team_id: str,
    *,
    after: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch remaining paginated members for one Linear team."""
    members: list[dict[str, Any]] = []
    cursor = after
    while True:
        variables: dict[str, object] = {"teamId": team_id, "first": _MEMBER_PAGE_SIZE}
        if cursor is not None:
            variables["after"] = cursor
        data = await graphql_request(http, _TEAM_MEMBERS_QUERY, variables=variables)
        team = data.get("team")
        batch, next_cursor = _extract_connection(
            team if isinstance(team, Mapping) else None, "members"
        )
        members.extend(batch)
        if next_cursor is None:
            return members
        cursor = next_cursor


async def list_teams(http: httpx.AsyncClient) -> list[dict[str, Any]]:
    """All Linear teams (including archived) with complete paginated memberships."""
    teams: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        variables: dict[str, object] = {"first": _PAGE_SIZE}
        if cursor is not None:
            variables["after"] = cursor
        data = await graphql_request(http, _TEAMS_QUERY, variables=variables)
        batch, next_cursor = _extract_connection(data, "teams")
        for team in batch:
            members_nodes, member_cursor = _extract_connection(team, "members")
            team_id = team.get("id")
            if member_cursor is not None and isinstance(team_id, str) and team_id:
                extra = await list_team_members(http, team_id, after=member_cursor)
                members_nodes.extend(extra)
            team["_resolved_members"] = members_nodes
            teams.append(team)
        if next_cursor is None:
            return teams
        cursor = next_cursor


def _build_filter(
    *,
    updated_after: str | None = None,
    team_id: str | None = None,
    multi_team: bool = False,
) -> dict[str, object] | None:
    flt: dict[str, object] = {}
    if updated_after is not None:
        flt["updatedAt"] = {"gte": updated_after}
    if team_id is not None:
        if multi_team:
            flt["accessibleTeams"] = {"some": {"id": {"eq": team_id}}}
        else:
            flt["team"] = {"id": {"eq": team_id}}
    return flt if flt else None


async def list_projects(
    http: httpx.AsyncClient,
    *,
    updated_after: str | None = None,
    team_id: str | None = None,
) -> list[dict[str, Any]]:
    """Paginated Linear projects (optionally filtered by ``updatedAt`` / team)."""
    projects: list[dict[str, Any]] = []
    cursor: str | None = None
    flt = _build_filter(updated_after=updated_after, team_id=team_id, multi_team=True)
    while True:
        variables: dict[str, object] = {"first": _PAGE_SIZE}
        if cursor is not None:
            variables["after"] = cursor
        if flt is not None:
            variables["filter"] = flt
        data = await graphql_request(http, _PROJECTS_QUERY, variables=variables)
        batch, next_cursor = _extract_connection(data, "projects")
        projects.extend(batch)
        if next_cursor is None:
            return projects
        cursor = next_cursor


async def list_cycles(
    http: httpx.AsyncClient,
    *,
    updated_after: str | None = None,
    team_id: str | None = None,
) -> list[dict[str, Any]]:
    """Paginated Linear cycles (optionally filtered by ``updatedAt`` / team)."""
    cycles: list[dict[str, Any]] = []
    cursor: str | None = None
    flt = _build_filter(updated_after=updated_after, team_id=team_id)
    while True:
        variables: dict[str, object] = {"first": _PAGE_SIZE}
        if cursor is not None:
            variables["after"] = cursor
        if flt is not None:
            variables["filter"] = flt
        data = await graphql_request(http, _CYCLES_QUERY, variables=variables)
        batch, next_cursor = _extract_connection(data, "cycles")
        cycles.extend(batch)
        if next_cursor is None:
            return cycles
        cursor = next_cursor


async def list_issue_comments(
    http: httpx.AsyncClient,
    issue_id: str,
    *,
    after: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch remaining paginated comments for one Linear issue."""
    comments: list[dict[str, Any]] = []
    cursor = after
    while True:
        variables: dict[str, object] = {"issueId": issue_id, "first": _COMMENT_PAGE_SIZE}
        if cursor is not None:
            variables["after"] = cursor
        data = await graphql_request(http, _ISSUE_COMMENTS_QUERY, variables=variables)
        issue = data.get("issue")
        batch, next_cursor = _extract_connection(
            issue if isinstance(issue, Mapping) else None, "comments"
        )
        comments.extend(batch)
        if next_cursor is None:
            return comments
        cursor = next_cursor


async def list_issues_page(
    http: httpx.AsyncClient,
    *,
    updated_after: str | None = None,
    after: str | None = None,
    team_id: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """One Relay page of Linear issues (with complete comment lists per issue)."""
    variables: dict[str, object] = {"first": _PAGE_SIZE}
    if after is not None:
        variables["after"] = after
    flt = _build_filter(updated_after=updated_after, team_id=team_id)
    if flt is not None:
        variables["filter"] = flt
    data = await graphql_request(http, _ISSUES_QUERY, variables=variables)
    batch, next_cursor = _extract_connection(data, "issues")
    for issue in batch:
        comment_nodes, comment_cursor = _extract_connection(issue, "comments")
        issue_id = issue.get("id")
        if comment_cursor is not None and isinstance(issue_id, str) and issue_id:
            extra = await list_issue_comments(http, issue_id, after=comment_cursor)
            comment_nodes.extend(extra)
        issue["_resolved_comments"] = comment_nodes
    return batch, next_cursor


async def list_issues(
    http: httpx.AsyncClient,
    *,
    updated_after: str | None = None,
    team_id: str | None = None,
) -> list[dict[str, Any]]:
    """All paginated Linear issues matching the optional filter."""
    issues: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        batch, next_cursor = await list_issues_page(
            http,
            updated_after=updated_after,
            after=cursor,
            team_id=team_id,
        )
        issues.extend(batch)
        if next_cursor is None:
            return issues
        cursor = next_cursor


async def list_comments(
    http: httpx.AsyncClient,
    *,
    updated_after: str | None = None,
) -> list[dict[str, Any]]:
    """Paginated Linear comments (used by incremental sync for standalone edits)."""
    comments: list[dict[str, Any]] = []
    cursor: str | None = None
    flt = _build_filter(updated_after=updated_after)
    while True:
        variables: dict[str, object] = {"first": _PAGE_SIZE}
        if cursor is not None:
            variables["after"] = cursor
        if flt is not None:
            variables["filter"] = flt
        data = await graphql_request(http, _COMMENTS_QUERY, variables=variables)
        batch, next_cursor = _extract_connection(data, "comments")
        comments.extend(batch)
        if next_cursor is None:
            return comments
        cursor = next_cursor


__all__ = (
    "API_URL",
    "fetch_viewer_email",
    "graphql_request",
    "list_comments",
    "list_cycles",
    "list_issue_comments",
    "list_issues",
    "list_issues_page",
    "list_projects",
    "list_team_members",
    "list_teams",
)
