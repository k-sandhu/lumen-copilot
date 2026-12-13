"""Approved connector & MCP server recommendations — pure matching (spec 0058, #1018).

Pure module (ADR-0004): no I/O, no framework or ORM imports, no network. It holds

* the curated **connector catalog** — display name, publisher, purpose, and the
  capability keywords each registered connector type is recommended for. A
  registered connector with no entry here is never recommended (fail-closed);
* the deterministic **tokenizer** (lower-case, camel/snake split, stop words, a
  tiny plural stemmer). URLs in a task are only ever tokenized, never fetched;
* the **matchers** for connector catalog entries and for a caller's MCP server
  (tool names, descriptions, input-schema property names);
* the **status vocabulary** and the deterministic **ranking** + reason text.

Everything that decides *which* connectors are approved or *which* MCP servers a
caller may see lives one layer up in
:mod:`app.services.integration_recommendations_service` — this module only scores
candidates it is handed.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from types import MappingProxyType

# --- Bounds (mirrored by the request model + contracts/openapi.yaml) ----------

TASK_MAX_CHARS = 2000
DEFAULT_LIMIT = 5
MAX_LIMIT = 20
MAX_SCOPE_SOURCE_IDS = 50
MAX_MATCHED_CAPABILITIES = 10
# Bounded work over a server-advertised tool snapshot (untrusted size).
MAX_TOOLS_PER_SERVER = 200
_MAX_TOOL_TEXT_CHARS = 1000

# --- Scoring weights (spec 0058 §3) ------------------------------------------

CONNECTOR_NAME_WEIGHT = 4
CONNECTOR_KEYWORD_WEIGHT = 1
MCP_SERVER_NAME_WEIGHT = 4
MCP_TOOL_NAME_WEIGHT = 2
MCP_TOOL_TEXT_WEIGHT = 1


class IntegrationKind(str, enum.Enum):
    """What a recommendation points at (contract ``IntegrationRecommendation.kind``)."""

    CONNECTOR = "connector"
    MCP_SERVER = "mcp_server"


class ApprovalStatus(str, enum.Enum):
    """What must happen before the integration is usable (spec 0058 §4)."""

    CONNECTED = "connected"
    AVAILABLE = "available"
    ADMIN_REQUIRED = "admin_required"


class ConnectionIssue(str, enum.Enum):
    """Why a visible source of a connector type is not healthy (spec 0058 §4)."""

    REAUTHORIZE_REQUIRED = "reauthorize_required"
    CONNECTION_FAILED = "connection_failed"
    CONSENT_PENDING = "consent_pending"


# --- Connector catalog --------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Capability:
    """One thing a connector is useful for, with the task keywords that signal it."""

    label: str
    keywords: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ConnectorCatalogEntry:
    """Curated, user-facing metadata for one registered connector type.

    ``names`` are distinctive brand tokens (matched unstemmed, weighted high);
    brands that are also everyday words (``box``, ``linear``, ``notion``) live in
    a capability's ``keywords`` instead so they cannot dominate the ranking.
    The first capability is the entry's primary one.
    """

    type: str
    name: str
    publisher: str
    purpose: str
    names: tuple[str, ...]
    capabilities: tuple[Capability, ...]


_ISSUES = "issue tracking"
_CODE = "source code"
_FILES = "documents & files"
_WIKI = "knowledge base"
_CALENDAR = "calendar"
_EMAIL = "email"
_CRM = "CRM"
_SUPPORT = "customer support"
_CHAT = "team chat"
_DESIGN = "design"
_ITSM = "IT service management"
_WEB = "web pages"
_STORAGE = "object storage"
_PROJECTS = "project management"


def _entry(
    connector_type: str,
    name: str,
    publisher: str,
    purpose: str,
    names: tuple[str, ...],
    *capabilities: tuple[str, tuple[str, ...]],
) -> ConnectorCatalogEntry:
    return ConnectorCatalogEntry(
        type=connector_type,
        name=name,
        publisher=publisher,
        purpose=purpose,
        names=names,
        capabilities=tuple(Capability(label, keywords) for label, keywords in capabilities),
    )


_CATALOG_ENTRIES: tuple[ConnectorCatalogEntry, ...] = (
    _entry(
        "asana",
        "Asana",
        "Asana",
        "Read Asana projects, tasks and comments so answers can cite project status.",
        ("asana",),
        (
            _PROJECTS,
            (
                "project",
                "milestone",
                "assignee",
                "deliverable",
                "workstream",
                "timeline",
                "subtask",
            ),
        ),
    ),
    _entry(
        "bitbucket",
        "Bitbucket",
        "Atlassian",
        "Read Bitbucket repositories, pull requests and issues.",
        ("bitbucket",),
        (_CODE, ("repository", "repo", "code", "codebase", "commit", "branch", "pull", "merge")),
        (_ISSUES, ("issue", "bug")),
    ),
    _entry(
        "box",
        "Box",
        "Box",
        "Read files and folders stored in Box.",
        (),
        (_FILES, ("box", "file", "folder", "document", "contract", "pdf", "agreement")),
    ),
    _entry(
        "confluence",
        "Confluence",
        "Atlassian",
        "Read Confluence spaces, pages and attachments (wikis, runbooks, specs).",
        ("confluence",),
        (
            _WIKI,
            (
                "wiki",
                "page",
                "space",
                "documentation",
                "runbook",
                "spec",
                "specification",
                "knowledge",
                "onboarding",
                "handbook",
                "policy",
            ),
        ),
    ),
    _entry(
        "dropbox",
        "Dropbox",
        "Dropbox",
        "Read files and folders stored in Dropbox.",
        ("dropbox",),
        (_FILES, ("file", "folder", "document", "pdf", "shared", "presentation")),
    ),
    _entry(
        "figma",
        "Figma",
        "Figma",
        "Read Figma design files, frames and comments.",
        ("figma",),
        (
            _DESIGN,
            ("design", "mockup", "wireframe", "prototype", "ui", "ux", "component", "frame"),
        ),
    ),
    _entry(
        "gcal",
        "Google Calendar",
        "Google",
        "Read Google Calendar events, attendees and agendas.",
        ("gcal",),
        (
            _CALENDAR,
            (
                "calendar",
                "meeting",
                "event",
                "schedule",
                "availability",
                "agenda",
                "invite",
                "appointment",
                "google",
            ),
        ),
    ),
    _entry(
        "gdrive",
        "Google Drive",
        "Google",
        "Read Google Drive files: Docs, Sheets, Slides, PDFs and folders.",
        ("gdrive",),
        (
            _FILES,
            (
                "drive",
                "google",
                "doc",
                "document",
                "sheet",
                "spreadsheet",
                "slide",
                "deck",
                "file",
                "folder",
            ),
        ),
    ),
    _entry(
        "github",
        "GitHub",
        "GitHub",
        "Read GitHub repositories, pull requests, issues and releases.",
        ("github",),
        (
            _CODE,
            ("repository", "repo", "code", "codebase", "commit", "branch", "pull", "release"),
        ),
        (_ISSUES, ("issue", "bug")),
    ),
    _entry(
        "gitlab",
        "GitLab",
        "GitLab",
        "Read GitLab projects, merge requests, issues and pipelines.",
        ("gitlab",),
        (
            _CODE,
            ("repository", "repo", "code", "codebase", "commit", "branch", "merge", "pipeline"),
        ),
        (_ISSUES, ("issue", "bug")),
    ),
    _entry(
        "gmail",
        "Gmail",
        "Google",
        "Read Gmail messages, threads and attachments.",
        ("gmail",),
        (
            _EMAIL,
            (
                "email",
                "mail",
                "inbox",
                "message",
                "thread",
                "attachment",
                "correspondence",
                "google",
            ),
        ),
    ),
    _entry(
        "hubspot",
        "HubSpot",
        "HubSpot",
        "Read HubSpot CRM contacts, companies and deals.",
        ("hubspot",),
        (
            _CRM,
            (
                "crm",
                "contact",
                "company",
                "deal",
                "pipeline",
                "lead",
                "marketing",
                "customer",
                "prospect",
            ),
        ),
    ),
    _entry(
        "intercom",
        "Intercom",
        "Intercom",
        "Read Intercom conversations and help-center articles.",
        ("intercom",),
        (_SUPPORT, ("conversation", "customer", "support", "helpdesk", "inbox", "article")),
    ),
    _entry(
        "jira",
        "Jira",
        "Atlassian",
        "Read Jira issues, comments and attachments so answers can cite tickets.",
        ("jira",),
        (
            _ISSUES,
            (
                "issue",
                "ticket",
                "bug",
                "sprint",
                "epic",
                "story",
                "backlog",
                "kanban",
                "defect",
            ),
        ),
    ),
    _entry(
        "linear",
        "Linear",
        "Linear",
        "Read Linear issues, projects and cycles.",
        (),
        (_ISSUES, ("linear", "issue", "ticket", "bug", "cycle", "backlog", "triage")),
        (_PROJECTS, ("roadmap", "project")),
    ),
    _entry(
        "msteams",
        "Microsoft Teams",
        "Microsoft",
        "Read Microsoft Teams channels, chats and shared files.",
        ("msteams",),
        (
            _CHAT,
            (
                "teams",
                "microsoft",
                "channel",
                "chat",
                "message",
                "conversation",
                "meeting",
                "discussion",
            ),
        ),
    ),
    _entry(
        "notion",
        "Notion",
        "Notion",
        "Read Notion pages and databases.",
        (),
        (
            _WIKI,
            ("notion", "wiki", "page", "note", "documentation", "knowledge", "database", "doc"),
        ),
    ),
    _entry(
        "s3_bucket",
        "S3-compatible bucket",
        "S3-compatible storage providers",
        "Read documents stored in an S3-compatible object-storage bucket.",
        ("s3",),
        (
            _STORAGE,
            (
                "bucket",
                "object",
                "storage",
                "aws",
                "minio",
                "archive",
                "export",
                "csv",
                "parquet",
                "dataset",
            ),
        ),
    ),
    _entry(
        "salesforce",
        "Salesforce",
        "Salesforce",
        "Read Salesforce accounts, opportunities, leads, contacts and cases.",
        ("salesforce", "sfdc"),
        (
            _CRM,
            (
                "crm",
                "account",
                "opportunity",
                "lead",
                "contact",
                "case",
                "pipeline",
                "customer",
                "deal",
                "forecast",
                "quota",
            ),
        ),
    ),
    _entry(
        "servicenow",
        "ServiceNow",
        "ServiceNow",
        "Read ServiceNow incidents, changes and knowledge articles.",
        ("servicenow",),
        (_ITSM, ("incident", "outage", "itsm", "cmdb", "change", "ticket", "sla")),
    ),
    _entry(
        "sharepoint",
        "SharePoint Online",
        "Microsoft",
        "Read SharePoint Online sites and document libraries.",
        ("sharepoint",),
        (
            _FILES,
            (
                "site",
                "intranet",
                "library",
                "document",
                "file",
                "folder",
                "microsoft",
                "office",
                "word",
                "excel",
                "powerpoint",
            ),
        ),
    ),
    _entry(
        "slack",
        "Slack",
        "Slack",
        "Read Slack channels, threads and shared files.",
        ("slack",),
        (
            _CHAT,
            ("channel", "message", "thread", "chat", "conversation", "discussion", "announcement"),
        ),
    ),
    _entry(
        "web",
        "Website",
        "Lumen (built-in)",
        "Import public web pages, RSS/Atom feeds or sitemaps (fetched only after you add it).",
        (),
        (
            _WEB,
            (
                "website",
                "web",
                "webpage",
                "url",
                "link",
                "blog",
                "sitemap",
                "feed",
                "rss",
                "article",
                "http",
                "https",
            ),
        ),
    ),
    _entry(
        "zendesk",
        "Zendesk",
        "Zendesk",
        "Read Zendesk tickets, comments and help-center articles.",
        ("zendesk",),
        (
            _SUPPORT,
            ("ticket", "support", "customer", "helpdesk", "macro", "sla", "complaint", "agent"),
        ),
    ),
)

CONNECTOR_CATALOG: Mapping[str, ConnectorCatalogEntry] = MappingProxyType(
    {entry.type: entry for entry in _CATALOG_ENTRIES}
)


# --- Tokenizer ----------------------------------------------------------------

_STOPWORDS: frozenset[str] = frozenset(
    """
    a about above after again against all also am an and any are as at be because been
    before being below between both but by can could did do does doing don down during
    each etc few for from further had has have having he her here hers herself him
    himself his how i if in into is it its itself just let like lumen may me might mine
    more most must my myself need no nor not now of off on once only or other our ours
    ourselves out over own please same shall she should so some such than that the
    their theirs them themselves then there these they this those through to too under
    until up us very via want was we were what when where which while who whom whose
    why will with would yes yet you your yours yourself yourselves task tasks
    """.split()
)

# Generic API vocabulary every MCP tool uses; it carries no signal on its own.
_MCP_GENERIC: frozenset[str] = frozenset(
    """
    add api array boolean create cursor data default delete false fetch find get given id
    ids info information input integer item list limit name null number object offset
    optional output page param parameter query read remove required result return search set
    show specified string tool true type update use using value
    """.split()
)

_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_WORD = re.compile(r"[a-z0-9]+")


def stem(token: str) -> str:
    """A tiny, deterministic plural stemmer applied to both task and catalog terms.

    ``issues`` → ``issue``, ``repositories`` → ``repository``; words ending in
    ``ss``/``us``/``is`` (``class``, ``status``, ``analysis``) are left alone.
    """
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
        return token[:-1]
    return token


def _words(text: str) -> list[str]:
    """Lower-cased alphanumeric words (camelCase split), minus stop words / noise."""
    spaced = _CAMEL.sub(r"\1 \2", text)
    return [
        word
        for word in _WORD.findall(spaced.lower())
        if len(word) >= 2 and not word.isdigit() and word not in _STOPWORDS
    ]


@dataclass(frozen=True, slots=True)
class TaskTokens:
    """A task's matching vocabulary: the raw words and their stems."""

    raw: frozenset[str]
    stems: frozenset[str]


def analyze_task(text: str) -> TaskTokens:
    """Tokenize a task description (bounded by the caller to ``TASK_MAX_CHARS``)."""
    words = _words(text)
    return TaskTokens(raw=frozenset(words), stems=frozenset(stem(w) for w in words))


def _stems(text: str) -> frozenset[str]:
    return frozenset(stem(w) for w in _words(text))


# --- Connector matching -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ConnectorMatch:
    """How (and how strongly) one catalog entry matched a task."""

    entry: ConnectorCatalogEntry
    score: int
    matched_capabilities: tuple[str, ...]
    matched_terms: tuple[str, ...]


@cache
def _keyword_stems(entry_type: str) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    """Per capability: ``(label, ((stem, display keyword), ...))`` — computed once."""
    entry = CONNECTOR_CATALOG[entry_type]
    return tuple(
        (cap.label, tuple((stem(keyword), keyword) for keyword in cap.keywords))
        for cap in entry.capabilities
    )


def match_connector(entry: ConnectorCatalogEntry, tokens: TaskTokens) -> ConnectorMatch | None:
    """Score one catalog entry against a task, or ``None`` when nothing matched.

    Each distinct brand name scores :data:`CONNECTOR_NAME_WEIGHT`; each distinct
    capability keyword (by stem) scores :data:`CONNECTOR_KEYWORD_WEIGHT` once even
    if it appears under two capabilities. A brand-only match reports the primary
    capability so the caller always gets a reason.
    """
    names = [name for name in entry.names if name in tokens.raw or name in tokens.stems]
    labels: list[str] = []
    terms: dict[str, str] = {}
    for label, keywords in _keyword_stems(entry.type):
        hit = False
        for keyword_stem, display in keywords:
            if keyword_stem in tokens.stems:
                hit = True
                terms.setdefault(keyword_stem, display)
        if hit:
            labels.append(label)
    score = CONNECTOR_NAME_WEIGHT * len(names) + CONNECTOR_KEYWORD_WEIGHT * len(terms)
    if score <= 0:
        return None
    if not labels:
        labels.append(entry.capabilities[0].label)
    return ConnectorMatch(
        entry=entry,
        score=score,
        matched_capabilities=tuple(labels)[:MAX_MATCHED_CAPABILITIES],
        matched_terms=tuple(names) + tuple(terms.values()),
    )


# --- MCP matching -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class McpToolCandidate:
    """One enabled tool on a caller's ready MCP server (policy already applied).

    ``name`` is the namespaced registry name (``mcp:<slug>:<tool>``); ``usable_now``
    is the effective policy's "enabled and no approval required".
    """

    name: str
    raw_name: str
    description: str
    schema_properties: tuple[str, ...]
    usable_now: bool


@dataclass(frozen=True, slots=True)
class McpServerCandidate:
    """A caller-visible, enabled, ready MCP server and its enabled tools."""

    id: str
    name: str
    tools: tuple[McpToolCandidate, ...]


@dataclass(frozen=True, slots=True)
class McpServerMatch:
    """How (and how strongly) one MCP server matched a task."""

    server: McpServerCandidate
    score: int
    matched_tools: tuple[McpToolCandidate, ...]


def _mcp_terms(text: str) -> frozenset[str]:
    return _stems(text[:_MAX_TOOL_TEXT_CHARS]) - _MCP_GENERIC


def match_mcp_server(server: McpServerCandidate, tokens: TaskTokens) -> McpServerMatch | None:
    """Score one MCP server against a task, or ``None`` when nothing usable matched.

    A task stem scores once, at the best weight it reached: server name
    (:data:`MCP_SERVER_NAME_WEIGHT`), a tool name (:data:`MCP_TOOL_NAME_WEIGHT`), or
    a tool description / input-schema property (:data:`MCP_TOOL_TEXT_WEIGHT`).
    Generic API words (``get``, ``list``, ``search`` …) never count. A server-name
    only match offers all of the server's enabled tools.
    """
    wanted = tokens.stems - _MCP_GENERIC
    if not wanted or not server.tools:
        return None
    best: dict[str, int] = {}

    def _credit(hits: Iterable[str], weight: int) -> None:
        for hit in hits:
            if best.get(hit, 0) < weight:
                best[hit] = weight

    _credit(wanted & _mcp_terms(server.name), MCP_SERVER_NAME_WEIGHT)
    matched: list[McpToolCandidate] = []
    for tool in server.tools[:MAX_TOOLS_PER_SERVER]:
        name_hits = wanted & _mcp_terms(tool.raw_name)
        text_hits = wanted & (
            _mcp_terms(tool.description) | _mcp_terms(" ".join(tool.schema_properties))
        )
        if name_hits or text_hits:
            matched.append(tool)
            _credit(name_hits, MCP_TOOL_NAME_WEIGHT)
            _credit(text_hits, MCP_TOOL_TEXT_WEIGHT)
    if not best:
        return None
    if not matched:
        matched = list(server.tools[:MAX_TOOLS_PER_SERVER])
    ordered = sorted(matched, key=lambda t: (not t.usable_now, t.name))
    return McpServerMatch(
        server=server,
        score=sum(best.values()),
        matched_tools=tuple(ordered[:MAX_MATCHED_CAPABILITIES]),
    )


# --- Recommendations ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Recommendation:
    """One ranked recommendation (contract ``IntegrationRecommendation``)."""

    kind: IntegrationKind
    id: str
    name: str
    publisher: str | None
    purpose: str
    scopes: tuple[str, ...]
    approval_status: ApprovalStatus
    connection_issue: ConnectionIssue | None
    reason: str
    matched_capabilities: tuple[str, ...]
    score: int

    @property
    def already_connected(self) -> bool:
        """True exactly when the integration is usable now (spec 0058 §4)."""
        return self.approval_status is ApprovalStatus.CONNECTED


_ISSUE_SENTENCE = {
    ConnectionIssue.REAUTHORIZE_REQUIRED: (
        "Its existing connection was revoked or expired and must be re-authorized."
    ),
    ConnectionIssue.CONNECTION_FAILED: (
        "Its existing connection failed on the last sync; check it in Sources."
    ),
    ConnectionIssue.CONSENT_PENDING: ("A connection was started but consent was never completed."),
}

_CONNECTOR_STATUS_SENTENCE = {
    ApprovalStatus.CONNECTED: "Already connected — you can use it now.",
    ApprovalStatus.AVAILABLE: "You can connect it in Sources; nothing is linked until you confirm.",
    ApprovalStatus.ADMIN_REQUIRED: "Ask an admin to connect it for your workspace.",
}


def _join(values: Iterable[str], limit: int = 5) -> str:
    return ", ".join(list(values)[:limit])


def connector_recommendation(
    match: ConnectorMatch,
    *,
    approval_status: ApprovalStatus,
    connection_issue: ConnectionIssue | None,
    scopes: tuple[str, ...],
) -> Recommendation:
    """Build a connector recommendation with its deterministic reason text.

    The reason echoes only catalog vocabulary (never the caller's raw task text).
    """
    entry = match.entry
    parts = [
        f"Helps with {_join(match.matched_capabilities)} "
        f"(matched: {_join(match.matched_terms)})."
    ]
    if connection_issue is not None:
        parts.append(_ISSUE_SENTENCE[connection_issue])
    parts.append(_CONNECTOR_STATUS_SENTENCE[approval_status])
    return Recommendation(
        kind=IntegrationKind.CONNECTOR,
        id=entry.type,
        name=entry.name,
        publisher=entry.publisher,
        purpose=entry.purpose,
        scopes=scopes,
        approval_status=approval_status,
        connection_issue=connection_issue,
        reason=" ".join(parts),
        matched_capabilities=match.matched_capabilities,
        score=match.score,
    )


def mcp_recommendation(match: McpServerMatch) -> Recommendation:
    """Build an MCP server recommendation (``connected`` iff a matched tool can run now)."""
    usable = any(tool.usable_now for tool in match.matched_tools)
    status = ApprovalStatus.CONNECTED if usable else ApprovalStatus.ADMIN_REQUIRED
    tools = _join(tool.raw_name for tool in match.matched_tools)
    next_step = (
        "Ready to use — add the tools to an assistant's tool allow-list."
        if usable
        else "These tools need admin pre-approval before they can run."
    )
    return Recommendation(
        kind=IntegrationKind.MCP_SERVER,
        id=match.server.id,
        name=match.server.name,
        publisher=None,
        purpose="Your registered MCP server's tools.",
        scopes=(),
        approval_status=status,
        connection_issue=None,
        reason=f"Your MCP server has matching tools: {tools}. {next_step}",
        matched_capabilities=tuple(tool.name for tool in match.matched_tools),
        score=match.score,
    )


def rank(recommendations: Iterable[Recommendation], *, limit: int) -> list[Recommendation]:
    """Deterministic order: score desc, usable-now first, then kind, name, id."""
    ordered = sorted(
        recommendations,
        key=lambda r: (
            -r.score,
            r.approval_status is not ApprovalStatus.CONNECTED,
            r.kind.value,
            r.name.casefold(),
            r.id,
        ),
    )
    return ordered[: max(0, limit)]


__all__ = [
    "CONNECTOR_CATALOG",
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "MAX_MATCHED_CAPABILITIES",
    "MAX_SCOPE_SOURCE_IDS",
    "TASK_MAX_CHARS",
    "ApprovalStatus",
    "Capability",
    "ConnectionIssue",
    "ConnectorCatalogEntry",
    "ConnectorMatch",
    "IntegrationKind",
    "McpServerCandidate",
    "McpServerMatch",
    "McpToolCandidate",
    "Recommendation",
    "TaskTokens",
    "analyze_task",
    "connector_recommendation",
    "match_connector",
    "match_mcp_server",
    "mcp_recommendation",
    "rank",
    "stem",
]
