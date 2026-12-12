"""Sources routes — list / add / sync / delete (#20, ADR-0009 §5).

Contract-first: shapes match ``contracts/openapi.yaml`` (``SourceCreate`` →
``Source``; ``SourceList`` with cursor pagination; ``204`` delete; ``200``/``202``
sync). This module exposes a module-level ``router`` and is **auto-discovered**
(``api/v1/__init__.py`` scans for it) — no edit to the aggregator.

Routers validate in → call **one** service → shape out (ADR-0004): all
orchestration (ownership/tenancy enforcement, connector resolution + SSRF check,
audit, the sync enqueue, the cursor codec) lives in ``services.sources_service``;
this layer only (de)serialises and threads correlation context.

**Tenancy + ownership (spec 0004 §2.1/§2.2, INV-1/INV-2).** A source's
``tenant_id``/``owner_id`` come from the resolved principal (the token, never
request input). A source in another tenant or owned by another user is reported
as **404** (existence non-disclosure): the service returns ``None``/``False`` and
this router maps that to ``NotFoundError``, never 403. Every route requires the
bearer token; unauthenticated → 401 via ``current_user`` (INV-4).

**SSRF (ADR-0009 §3).** ``POST /sources`` validates + SSRF-checks the URL via the
connector; a blocked or invalid URL raises a typed ``ConnectorConfigError`` →
**422** with a Problem ``code`` (``url_blocked`` for an SSRF rejection). Mapped by
the global exception handler (the error is an ``AppError`` subclass), so this
router does not special-case it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, model_serializer

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    OAuthStateStoreDep,
    OAuthTokenHttpDep,
    ObjectStoreDep,
    SettingsDep,
    authenticated_denial_context,
    extract_request_id,
)
from app.connectors.oauth import REAUTHORIZE_REQUIRED
from app.core.errors import NotFoundError
from app.domain.entities import Source, SourceStatus, WebSourceMode
from app.services.connector_oauth_service import ConnectorOAuthService
from app.services.sources_service import SourcePage, SourcesService

router = APIRouter(prefix="/sources", tags=["sources"])


# --- Wire models (mirror contracts/openapi.yaml) ---------------------------


class SourceConfigResponse(BaseModel):
    """``#/components/schemas/WebSourceConfig`` — the web connector's ``{url, mode}``.

    ``additionalProperties: false`` in the contract: the internal ``collection_id``
    the service stores on the source config is **not** exposed — only ``url`` and
    ``mode`` are projected onto the wire. The frozen contract marks **both**
    ``url`` and ``mode`` required, so ``mode`` is non-null on every response: it is
    populated from a URL heuristic at creation and refined during sync.
    """

    model_config = {"extra": "forbid"}

    url: str
    mode: WebSourceMode


class GdriveMyDriveConfigResponse(BaseModel):
    """``#/components/schemas/GdriveMyDriveConfig`` — closed: no id keys exist."""

    model_config = {"extra": "forbid"}

    mode: Literal["my_drive"]


class GdriveFolderConfigResponse(BaseModel):
    """``#/components/schemas/GdriveFolderConfig`` — ``folder_id`` required."""

    model_config = {"extra": "forbid"}

    mode: Literal["folder"]
    folder_id: str = Field(min_length=1)
    drive_id: str | None = Field(default=None, min_length=1)

    @model_serializer
    def _contract_shape(self) -> dict[str, str]:
        out = {"mode": self.mode, "folder_id": self.folder_id}
        if self.drive_id is not None:
            out["drive_id"] = self.drive_id
        return out


class GdriveSharedDriveConfigResponse(BaseModel):
    """``#/components/schemas/GdriveSharedDriveConfig`` — ``drive_id`` only."""

    model_config = {"extra": "forbid"}

    mode: Literal["shared_drive"]
    drive_id: str = Field(min_length=1)


GdriveSourceConfigResponse = Annotated[
    GdriveMyDriveConfigResponse | GdriveFolderConfigResponse | GdriveSharedDriveConfigResponse,
    Field(discriminator="mode"),
]


class ConfluenceSourceConfigResponse(BaseModel):
    """``#/components/schemas/ConfluenceSourceConfig``."""

    model_config = {"extra": "forbid"}

    cloud_id: str = Field(min_length=1)
    space_keys: list[str] = Field(min_length=1)
    site_url: str | None = None
    include_attachments: bool = True
    include_comments: bool = True

    @model_serializer
    def _contract_shape(self) -> dict[str, object]:
        out: dict[str, object] = {
            "cloud_id": self.cloud_id,
            "space_keys": self.space_keys,
            "include_attachments": self.include_attachments,
            "include_comments": self.include_comments,
        }
        if self.site_url is not None:
            out["site_url"] = self.site_url
        return out


class JiraSourceConfigResponse(BaseModel):
    """``#/components/schemas/JiraSourceConfig``."""

    model_config = {"extra": "forbid"}

    cloud_id: str = Field(min_length=1)
    site_url: str | None = None
    project_keys: list[str] | None = None

    @model_serializer
    def _contract_shape(self) -> dict[str, object]:
        out: dict[str, object] = {"cloud_id": self.cloud_id}
        if self.site_url is not None:
            out["site_url"] = self.site_url
        if self.project_keys is not None:
            out["project_keys"] = self.project_keys
        return out


class NotionWorkspaceConfigResponse(BaseModel):
    model_config = {"extra": "forbid"}

    mode: Literal["workspace"]


class NotionPageConfigResponse(BaseModel):
    model_config = {"extra": "forbid"}

    mode: Literal["page"]
    root_page_id: str = Field(min_length=1)


class NotionDatabaseConfigResponse(BaseModel):
    model_config = {"extra": "forbid"}

    mode: Literal["database"]
    database_id: str = Field(min_length=1)


NotionSourceConfigResponse = Annotated[
    NotionWorkspaceConfigResponse | NotionPageConfigResponse | NotionDatabaseConfigResponse,
    Field(discriminator="mode"),
]


class GitHubSourceConfigResponse(BaseModel):
    """``#/components/schemas/GitHubSourceConfig``."""

    model_config = {"extra": "forbid"}

    org: str | None = None
    repos: list[str] | None = None
    branch: str | None = None
    include_code: bool = True
    include_issues: bool = True
    include_prs: bool = True
    direct_only: bool = False

    @model_serializer
    def _contract_shape(self) -> dict[str, object]:
        out: dict[str, object] = {
            "include_code": self.include_code,
            "include_issues": self.include_issues,
            "include_prs": self.include_prs,
            "direct_only": self.direct_only,
        }
        if self.org is not None:
            out["org"] = self.org
        if self.repos is not None:
            out["repos"] = self.repos
        if self.branch is not None:
            out["branch"] = self.branch
        return out


class SourceResponse(BaseModel):
    """``#/components/schemas/WebSource`` — the (pre-0.7.0) web wire projection.

    The serializer is contract-exact: ``last_synced_at`` is required-nullable
    (always emitted), ``last_error`` is optional non-nullable (emitted only when
    set) — so this model must NOT rely on route-level ``exclude_none``.
    """

    model_config = {"extra": "forbid"}

    id: UUID
    type: Literal["web"] = "web"
    config: SourceConfigResponse
    status: SourceStatus
    indexed_count: int
    last_synced_at: datetime | None = None
    last_error: str | None = None
    owner_id: UUID
    created_at: datetime
    updated_at: datetime

    @model_serializer
    def _contract_shape(self) -> dict[str, object]:
        out: dict[str, object] = {
            "id": self.id,
            "type": self.type,
            "config": self.config,
            "status": self.status,
            "indexed_count": self.indexed_count,
            "last_synced_at": self.last_synced_at,
            "owner_id": self.owner_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.last_error is not None:
            out["last_error"] = self.last_error
        return out


class GdriveSourceResponse(BaseModel):
    """``#/components/schemas/GdriveSource`` — the managed-source wire projection.

    The four health fields are contract-**required** (nullable where absence is
    a value), so the serializer always emits them; ``last_error`` stays optional
    non-nullable like the web branch.
    """

    model_config = {"extra": "forbid"}

    id: UUID
    type: Literal["gdrive"] = "gdrive"
    config: GdriveSourceConfigResponse
    status: SourceStatus
    indexed_count: int
    last_synced_at: datetime | None = None
    last_error: str | None = None
    connected_account: dict[str, str] | None = None
    acl_synced_at: datetime | None = None
    unmapped_acl_count: int | None = None
    reauthorize_required: bool = False
    owner_id: UUID
    created_at: datetime
    updated_at: datetime

    @model_serializer
    def _contract_shape(self) -> dict[str, object]:
        out: dict[str, object] = {
            "id": self.id,
            "type": self.type,
            "config": self.config,
            "status": self.status,
            "indexed_count": self.indexed_count,
            "last_synced_at": self.last_synced_at,
            "connected_account": self.connected_account,
            "acl_synced_at": self.acl_synced_at,
            "unmapped_acl_count": self.unmapped_acl_count,
            "reauthorize_required": self.reauthorize_required,
            "owner_id": self.owner_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.last_error is not None:
            out["last_error"] = self.last_error
        return out


class ConfluenceSourceResponse(BaseModel):
    """``#/components/schemas/ConfluenceSource``."""

    model_config = {"extra": "forbid"}

    id: UUID
    type: Literal["confluence"] = "confluence"
    config: ConfluenceSourceConfigResponse
    status: SourceStatus
    indexed_count: int
    last_synced_at: datetime | None = None
    last_error: str | None = None
    connected_account: dict[str, str] | None = None
    acl_synced_at: datetime | None = None
    unmapped_acl_count: int | None = None
    reauthorize_required: bool = False
    owner_id: UUID
    created_at: datetime
    updated_at: datetime

    @model_serializer
    def _contract_shape(self) -> dict[str, object]:
        out: dict[str, object] = {
            "id": self.id,
            "type": self.type,
            "config": self.config,
            "status": self.status,
            "indexed_count": self.indexed_count,
            "last_synced_at": self.last_synced_at,
            "connected_account": self.connected_account,
            "acl_synced_at": self.acl_synced_at,
            "unmapped_acl_count": self.unmapped_acl_count,
            "reauthorize_required": self.reauthorize_required,
            "owner_id": self.owner_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.last_error is not None:
            out["last_error"] = self.last_error
        return out


class JiraSourceResponse(BaseModel):
    """``#/components/schemas/JiraSource``."""

    model_config = {"extra": "forbid"}

    id: UUID
    type: Literal["jira"] = "jira"
    config: JiraSourceConfigResponse
    status: SourceStatus
    indexed_count: int
    last_synced_at: datetime | None = None
    last_error: str | None = None
    connected_account: dict[str, str] | None = None
    acl_synced_at: datetime | None = None
    unmapped_acl_count: int | None = None
    reauthorize_required: bool = False
    owner_id: UUID
    created_at: datetime
    updated_at: datetime

    @model_serializer
    def _contract_shape(self) -> dict[str, object]:
        out: dict[str, object] = {
            "id": self.id,
            "type": self.type,
            "config": self.config,
            "status": self.status,
            "indexed_count": self.indexed_count,
            "last_synced_at": self.last_synced_at,
            "connected_account": self.connected_account,
            "acl_synced_at": self.acl_synced_at,
            "unmapped_acl_count": self.unmapped_acl_count,
            "reauthorize_required": self.reauthorize_required,
            "owner_id": self.owner_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.last_error is not None:
            out["last_error"] = self.last_error
        return out


class NotionSourceResponse(BaseModel):
    """``#/components/schemas/NotionSource``."""

    model_config = {"extra": "forbid"}

    id: UUID
    type: Literal["notion"] = "notion"
    config: NotionSourceConfigResponse
    status: SourceStatus
    indexed_count: int
    last_synced_at: datetime | None = None
    last_error: str | None = None
    connected_account: dict[str, str] | None = None
    acl_synced_at: datetime | None = None
    unmapped_acl_count: int | None = None
    reauthorize_required: bool = False
    owner_id: UUID
    created_at: datetime
    updated_at: datetime

    @model_serializer
    def _contract_shape(self) -> dict[str, object]:
        out: dict[str, object] = {
            "id": self.id,
            "type": self.type,
            "config": self.config,
            "status": self.status,
            "indexed_count": self.indexed_count,
            "last_synced_at": self.last_synced_at,
            "connected_account": self.connected_account,
            "acl_synced_at": self.acl_synced_at,
            "unmapped_acl_count": self.unmapped_acl_count,
            "reauthorize_required": self.reauthorize_required,
            "owner_id": self.owner_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.last_error is not None:
            out["last_error"] = self.last_error
        return out


class GitHubSourceResponse(BaseModel):
    """``#/components/schemas/GitHubSource``."""

    model_config = {"extra": "forbid"}

    id: UUID
    type: Literal["github"] = "github"
    config: GitHubSourceConfigResponse
    status: SourceStatus
    indexed_count: int
    last_synced_at: datetime | None = None
    last_error: str | None = None
    connected_account: dict[str, str] | None = None
    acl_synced_at: datetime | None = None
    unmapped_acl_count: int | None = None
    reauthorize_required: bool = False
    owner_id: UUID
    created_at: datetime
    updated_at: datetime

    @model_serializer
    def _contract_shape(self) -> dict[str, object]:
        out: dict[str, object] = {
            "id": self.id,
            "type": self.type,
            "config": self.config,
            "status": self.status,
            "indexed_count": self.indexed_count,
            "last_synced_at": self.last_synced_at,
            "connected_account": self.connected_account,
            "acl_synced_at": self.acl_synced_at,
            "unmapped_acl_count": self.unmapped_acl_count,
            "reauthorize_required": self.reauthorize_required,
            "owner_id": self.owner_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.last_error is not None:
            out["last_error"] = self.last_error
        return out


SourceWireResponse = Annotated[
    SourceResponse
    | GdriveSourceResponse
    | ConfluenceSourceResponse
    | JiraSourceResponse
    | NotionSourceResponse
    | GitHubSourceResponse,
    Field(discriminator="type"),
]


class SourceListResponse(BaseModel):
    """``#/components/schemas/SourceList`` — a cursor-paginated page."""

    model_config = {"extra": "forbid"}

    items: list[SourceWireResponse]
    next_cursor: str | None = None


class SourceConnectResponse(BaseModel):
    """``#/components/schemas/SourceConnectResponse`` — the consent URL."""

    model_config = {"extra": "forbid"}

    authorization_url: str


class WebSourceCreateRequest(BaseModel):
    """``#/components/schemas/WebSourceCreate`` — ``{type: web, url}``."""

    model_config = {"extra": "forbid"}

    type: Literal["web"]
    url: str


class GdriveMyDriveConfigRequest(BaseModel):
    model_config = {"extra": "forbid"}

    mode: Literal["my_drive"]


class GdriveFolderConfigRequest(BaseModel):
    model_config = {"extra": "forbid"}

    mode: Literal["folder"]
    folder_id: str = Field(min_length=1)
    drive_id: str | None = Field(default=None, min_length=1)


class GdriveSharedDriveConfigRequest(BaseModel):
    model_config = {"extra": "forbid"}

    mode: Literal["shared_drive"]
    drive_id: str = Field(min_length=1)


GdriveConfigRequest = Annotated[
    GdriveMyDriveConfigRequest | GdriveFolderConfigRequest | GdriveSharedDriveConfigRequest,
    Field(discriminator="mode"),
]


class GdriveSourceCreateRequest(BaseModel):
    """``#/components/schemas/GdriveSourceCreate`` — ``{type: gdrive, config}``.

    The mode-discriminated config variants are **closed** (INV-8): a missing
    conditional id — or an id the mode does not take — fails validation.
    """

    model_config = {"extra": "forbid"}

    type: Literal["gdrive"]
    config: GdriveConfigRequest


class ConfluenceConfigRequest(BaseModel):
    model_config = {"extra": "forbid"}

    cloud_id: str = Field(min_length=1)
    space_keys: list[str] = Field(min_length=1)
    site_url: str | None = None
    include_attachments: bool = True
    include_comments: bool = True


class ConfluenceSourceCreateRequest(BaseModel):
    """``#/components/schemas/ConfluenceSourceCreate``."""

    model_config = {"extra": "forbid"}

    type: Literal["confluence"]
    config: ConfluenceConfigRequest


class JiraConfigRequest(BaseModel):
    model_config = {"extra": "forbid"}

    cloud_id: str = Field(min_length=1)
    site_url: str | None = None
    project_keys: list[str] | None = Field(default=None, min_length=1)


class JiraSourceCreateRequest(BaseModel):
    """``#/components/schemas/JiraSourceCreate``."""

    model_config = {"extra": "forbid"}

    type: Literal["jira"]
    config: JiraConfigRequest


class NotionWorkspaceConfigRequest(BaseModel):
    model_config = {"extra": "forbid"}

    mode: Literal["workspace"]


class NotionPageConfigRequest(BaseModel):
    model_config = {"extra": "forbid"}

    mode: Literal["page"]
    root_page_id: str = Field(min_length=1)


class NotionDatabaseConfigRequest(BaseModel):
    model_config = {"extra": "forbid"}

    mode: Literal["database"]
    database_id: str = Field(min_length=1)


NotionConfigRequest = Annotated[
    NotionWorkspaceConfigRequest | NotionPageConfigRequest | NotionDatabaseConfigRequest,
    Field(discriminator="mode"),
]


class NotionSourceCreateRequest(BaseModel):
    """``#/components/schemas/NotionSourceCreate``."""

    model_config = {"extra": "forbid"}

    type: Literal["notion"]
    config: NotionConfigRequest


class GitHubConfigRequest(BaseModel):
    model_config = {"extra": "forbid"}

    org: str | None = Field(default=None, min_length=1)
    repos: list[str] | None = Field(default=None, min_length=1)
    branch: str | None = Field(default=None, min_length=1)
    include_code: bool = True
    include_issues: bool = True
    include_prs: bool = True
    direct_only: bool = False


class GitHubSourceCreateRequest(BaseModel):
    """``#/components/schemas/GitHubSourceCreate``."""

    model_config = {"extra": "forbid"}

    type: Literal["github"]
    config: GitHubConfigRequest


SourceCreateRequest = Annotated[
    WebSourceCreateRequest
    | GdriveSourceCreateRequest
    | ConfluenceSourceCreateRequest
    | JiraSourceCreateRequest
    | NotionSourceCreateRequest
    | GitHubSourceCreateRequest,
    Field(discriminator="type"),
]


# --- Serialisation helpers --------------------------------------------------


def _config_response(config: dict[str, object]) -> SourceConfigResponse:
    """Project the stored config to the wire ``{url, mode}`` (drops internal keys).

    ``mode`` is contract-required (non-null): every stored web-source config gets
    a ``mode`` at creation (URL heuristic, refined during sync). As defence in
    depth — so a legacy/partial row can never emit a contract-invalid response —
    a missing or unrecognised ``mode`` falls back to ``page`` (the safe default).
    """
    url = config.get("url")
    mode_raw = config.get("mode")
    try:
        mode = WebSourceMode(mode_raw) if isinstance(mode_raw, str) else WebSourceMode.PAGE
    except ValueError:
        mode = WebSourceMode.PAGE
    return SourceConfigResponse(url=str(url) if url is not None else "", mode=mode)


def _gdrive_config_response(
    config: dict[str, object],
) -> GdriveMyDriveConfigResponse | GdriveFolderConfigResponse | GdriveSharedDriveConfigResponse:
    """Project a stored gdrive config onto its closed wire variant — fail closed.

    A stored config that fits no variant (unknown mode, a missing conditional
    id, an id the mode does not take) raises rather than emitting a
    contract-invalid shape: a malformed row is a defect surfaced as a 500, never
    a silently-wrong wire object (INV-8 on the way OUT).
    """
    mode = config.get("mode")
    folder_id = config.get("folder_id")
    drive_id = config.get("drive_id")
    if mode == "my_drive" and folder_id is None and drive_id is None:
        return GdriveMyDriveConfigResponse(mode="my_drive")
    if mode == "folder" and isinstance(folder_id, str) and folder_id:
        # An empty stored drive_id is malformed, not "absent" — fall through
        # to the fail-closed raise rather than emitting a contract-invalid id.
        if drive_id is None or (isinstance(drive_id, str) and drive_id):
            return GdriveFolderConfigResponse(
                mode="folder",
                folder_id=folder_id,
                drive_id=drive_id,
            )
    if mode == "shared_drive" and isinstance(drive_id, str) and drive_id and folder_id is None:
        return GdriveSharedDriveConfigResponse(mode="shared_drive", drive_id=drive_id)
    raise ValueError(f"stored gdrive config fits no contract variant (mode={mode!r})")


def _connected_account_response(source: Source) -> dict[str, str] | None:
    """The ``ConnectedAccount`` wire shape ({email}) — or null (never tokens)."""
    account = source.connected_account
    if not account:
        return None
    email = account.get("email")
    return {"email": str(email)} if isinstance(email, str) and email else None


def _reauthorize_required(source: Source) -> bool:
    """Whether the grant is dead (ADR-0019 §1): the sync task's sentinel, or a
    vanished credential (``auth_secret_ref`` SET NULL) on a connected source."""
    if source.last_error == REAUTHORIZE_REQUIRED:
        return True
    return source.auth_secret_ref is None and source.status != SourceStatus.PENDING_AUTH


def _confluence_config_response(config: dict[str, object]) -> ConfluenceSourceConfigResponse:
    """Project a stored confluence config onto its closed wire shape (drops internal keys)."""
    cloud_id = config.get("cloud_id")
    raw_spaces = config.get("space_keys")
    site_url = config.get("site_url")
    include_attachments = config.get("include_attachments", True)
    include_comments = config.get("include_comments", True)
    if (
        not isinstance(cloud_id, str)
        or not cloud_id
        or not isinstance(raw_spaces, list)
        or not raw_spaces
        or not all(isinstance(s, str) and s for s in raw_spaces)
        or (site_url is not None and (not isinstance(site_url, str) or not site_url))
        or not isinstance(include_attachments, bool)
        or not isinstance(include_comments, bool)
    ):
        raise ValueError("stored confluence config fits no contract variant")
    return ConfluenceSourceConfigResponse(
        cloud_id=cloud_id,
        space_keys=[str(s) for s in raw_spaces],
        site_url=site_url,
        include_attachments=include_attachments,
        include_comments=include_comments,
    )


def _jira_config_response(config: dict[str, object]) -> JiraSourceConfigResponse:
    """Project a stored jira config onto its closed wire shape (drops internal keys)."""
    cloud_id = config.get("cloud_id")
    site_url = config.get("site_url")
    raw_keys = config.get("project_keys")
    if (
        not isinstance(cloud_id, str)
        or not cloud_id
        or (site_url is not None and (not isinstance(site_url, str) or not site_url))
        or (
            raw_keys is not None
            and (
                not isinstance(raw_keys, list)
                or not raw_keys
                or not all(isinstance(k, str) and k for k in raw_keys)
            )
        )
    ):
        raise ValueError("stored jira config fits no contract variant")
    return JiraSourceConfigResponse(
        cloud_id=cloud_id,
        site_url=site_url,
        project_keys=[str(k) for k in raw_keys] if raw_keys is not None else None,
    )


def _notion_config_response(
    config: dict[str, object],
) -> NotionWorkspaceConfigResponse | NotionPageConfigResponse | NotionDatabaseConfigResponse:
    """Project a stored notion config onto its closed wire variant — fail closed."""
    mode = config.get("mode")
    root_page_id = config.get("root_page_id")
    database_id = config.get("database_id")
    if mode == "workspace" and root_page_id is None and database_id is None:
        return NotionWorkspaceConfigResponse(mode="workspace")
    if mode == "page" and isinstance(root_page_id, str) and root_page_id and database_id is None:
        return NotionPageConfigResponse(mode="page", root_page_id=root_page_id)
    if mode == "database" and isinstance(database_id, str) and database_id and root_page_id is None:
        return NotionDatabaseConfigResponse(mode="database", database_id=database_id)
    raise ValueError(f"stored notion config fits no contract variant (mode={mode!r})")


def _github_config_response(config: dict[str, object]) -> GitHubSourceConfigResponse:
    """Project a stored github config onto its closed wire shape (drops internal keys)."""
    org = config.get("org")
    raw_repos = config.get("repos")
    branch = config.get("branch")
    include_code = config.get("include_code", True)
    include_issues = config.get("include_issues", True)
    include_prs = config.get("include_prs", True)
    direct_only = config.get("direct_only", False)
    if (
        (org is not None and (not isinstance(org, str) or not org))
        or (
            raw_repos is not None
            and (
                not isinstance(raw_repos, list)
                or not raw_repos
                or not all(isinstance(r, str) and r for r in raw_repos)
            )
        )
        or (branch is not None and (not isinstance(branch, str) or not branch))
        or not isinstance(include_code, bool)
        or not isinstance(include_issues, bool)
        or not isinstance(include_prs, bool)
        or not isinstance(direct_only, bool)
    ):
        raise ValueError("stored github config fits no contract variant")
    return GitHubSourceConfigResponse(
        org=org,
        repos=[str(r) for r in raw_repos] if raw_repos is not None else None,
        branch=branch,
        include_code=include_code,
        include_issues=include_issues,
        include_prs=include_prs,
        direct_only=direct_only,
    )


def _to_response(
    source: Source,
) -> (
    SourceResponse
    | GdriveSourceResponse
    | ConfluenceSourceResponse
    | JiraSourceResponse
    | NotionSourceResponse
    | GitHubSourceResponse
):
    """Project a source onto its contract branch (discriminated by ``type``)."""
    if source.type == "web":
        return SourceResponse(
            id=source.id,
            type=source.type,
            config=_config_response(source.config),
            status=source.status,
            indexed_count=source.indexed_count,
            last_synced_at=source.last_synced_at,
            last_error=source.last_error,
            owner_id=source.owner_id,
            created_at=source.created_at,
            updated_at=source.updated_at,
        )
    connected_account = _connected_account_response(source)
    reauthorize_required = _reauthorize_required(source)
    if source.type == "confluence":
        return ConfluenceSourceResponse(
            id=source.id,
            type="confluence",
            config=_confluence_config_response(source.config),
            status=source.status,
            indexed_count=source.indexed_count,
            last_synced_at=source.last_synced_at,
            last_error=source.last_error,
            connected_account=connected_account,
            acl_synced_at=source.acl_synced_at,
            unmapped_acl_count=source.unmapped_acl_count,
            reauthorize_required=reauthorize_required,
            owner_id=source.owner_id,
            created_at=source.created_at,
            updated_at=source.updated_at,
        )
    if source.type == "jira":
        return JiraSourceResponse(
            id=source.id,
            type="jira",
            config=_jira_config_response(source.config),
            status=source.status,
            indexed_count=source.indexed_count,
            last_synced_at=source.last_synced_at,
            last_error=source.last_error,
            connected_account=connected_account,
            acl_synced_at=source.acl_synced_at,
            unmapped_acl_count=source.unmapped_acl_count,
            reauthorize_required=reauthorize_required,
            owner_id=source.owner_id,
            created_at=source.created_at,
            updated_at=source.updated_at,
        )
    if source.type == "notion":
        return NotionSourceResponse(
            id=source.id,
            type="notion",
            config=_notion_config_response(source.config),
            status=source.status,
            indexed_count=source.indexed_count,
            last_synced_at=source.last_synced_at,
            last_error=source.last_error,
            connected_account=connected_account,
            acl_synced_at=source.acl_synced_at,
            unmapped_acl_count=source.unmapped_acl_count,
            reauthorize_required=reauthorize_required,
            owner_id=source.owner_id,
            created_at=source.created_at,
            updated_at=source.updated_at,
        )
    if source.type == "github":
        return GitHubSourceResponse(
            id=source.id,
            type="github",
            config=_github_config_response(source.config),
            status=source.status,
            indexed_count=source.indexed_count,
            last_synced_at=source.last_synced_at,
            last_error=source.last_error,
            connected_account=connected_account,
            acl_synced_at=source.acl_synced_at,
            unmapped_acl_count=source.unmapped_acl_count,
            reauthorize_required=reauthorize_required,
            owner_id=source.owner_id,
            created_at=source.created_at,
            updated_at=source.updated_at,
        )
    return GdriveSourceResponse(
        id=source.id,
        type="gdrive",
        config=_gdrive_config_response(source.config),
        status=source.status,
        indexed_count=source.indexed_count,
        last_synced_at=source.last_synced_at,
        last_error=source.last_error,
        connected_account=connected_account,
        acl_synced_at=source.acl_synced_at,
        unmapped_acl_count=source.unmapped_acl_count,
        reauthorize_required=reauthorize_required,
        owner_id=source.owner_id,
        created_at=source.created_at,
        updated_at=source.updated_at,
    )


def _to_list_response(page: SourcePage) -> SourceListResponse:
    return SourceListResponse(
        items=[_to_response(s) for s in page.items],
        next_cursor=page.next_cursor,
    )


def _build_service(
    *,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    object_store: ObjectStoreDep,
    settings: SettingsDep,
    request: Request,
) -> SourcesService:
    """Assemble the per-request service from the identity + adapter + audit seams.

    The object store is the injected #22 adapter (the only object-store caller),
    used by ``delete`` to remove the ingested documents' backing objects (#269).
    """
    return SourcesService(
        session,
        tenant_id=tenant_id,
        owner_id=principal.user_id,
        roles=principal.roles,
        object_store=object_store,
        audit=make_audit_sink(tenant_id),
        denials=authenticated_denial_context(
            make_audit_sink,
            tenant_id=tenant_id,
            principal=principal,
            request=request,
        ),
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
        embedding_space_fingerprint=settings.embedding_space_fingerprint,
    )


# --- Routes -----------------------------------------------------------------


@router.get("", response_model=SourceListResponse)
async def list_sources(
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    object_store: ObjectStoreDep,
    settings: SettingsDep,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> SourceListResponse:
    """List the caller's own connected sources (cursor-paginated, newest first)."""
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        object_store=object_store,
        settings=settings,
        request=request,
    )
    page = await service.list_page(cursor=cursor, limit=limit)
    return _to_list_response(page)


@router.post(
    "",
    response_model=SourceWireResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_source(
    body: SourceCreateRequest,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    object_store: ObjectStoreDep,
    settings: SettingsDep,
) -> (
    SourceResponse
    | GdriveSourceResponse
    | ConfluenceSourceResponse
    | JiraSourceResponse
    | NotionSourceResponse
    | GitHubSourceResponse
):
    """Add a source — a web URL (any member) or a managed connector (admin only).

    Web: validates + SSRF-checks the URL (ADR-0009 §3) — a blocked or invalid
    URL is **422** (``url_blocked``); the source returns ``pending`` with the
    first sync enqueued. A known-failed embedding startup contract is **503**
    before persistence. Managed (``gdrive``): admin-gated at action time
    (ADR-0019 §1 — non-admin is **403**, audited); the source is created
    ``pending_auth`` and syncs only after the connect flow completes. Errors are
    typed ``AppError``\\ s mapped by the global handler.
    """
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        object_store=object_store,
        settings=settings,
        request=request,
    )
    if isinstance(body, WebSourceCreateRequest):
        source = await service.add(source_type=body.type, url=body.url)
    else:
        source = await service.add(
            source_type=body.type,
            config=body.config.model_dump(exclude_none=True),
        )
    await session.commit()
    return _to_response(source)


@router.post("/{source_id}/sync", response_model=SourceWireResponse)
async def sync_source(
    source_id: UUID,
    request: Request,
    response: Response,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    object_store: ObjectStoreDep,
    settings: SettingsDep,
) -> (
    SourceResponse
    | GdriveSourceResponse
    | ConfluenceSourceResponse
    | JiraSourceResponse
    | NotionSourceResponse
    | GitHubSourceResponse
):
    """Re-sync one of the caller's sources (re-fetch + re-index); else 404.

    Returns **202** with status ``syncing`` when a fresh sync was enqueued, or
    **200** (no-op) when the source was already ``syncing`` (the contract's two
    success codes). A non-owner or cross-tenant **web** source is **404**
    (INV-1/INV-2). Managed sources are admin-gated at action time (**403**,
    ADR-0019 §1) and cannot sync while awaiting consent (**409**
    ``source_pending_auth``, INV-8). A known-failed embedding startup contract
    is **503** without a status change.
    """
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        object_store=object_store,
        settings=settings,
        request=request,
    )
    result = await service.resync(source_id)
    if result is None:
        raise NotFoundError("Source not found.")
    source, enqueued = result
    await session.commit()
    response.status_code = status.HTTP_202_ACCEPTED if enqueued else status.HTTP_200_OK
    return _to_response(source)


@router.delete("/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_source(
    source_id: UUID,
    request: Request,
    response: Response,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    object_store: ObjectStoreDep,
    settings: SettingsDep,
) -> Response:
    """Delete a source; removes its docs + objects (+ backing collection if empty), else 404."""
    service = _build_service(
        session=session,
        principal=principal,
        tenant_id=tenant_id,
        make_audit_sink=make_audit_sink,
        object_store=object_store,
        settings=settings,
        request=request,
    )
    deleted = await service.delete(source_id)
    if not deleted:
        raise NotFoundError("Source not found.")
    await session.commit()
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


# --- Managed-connector OAuth (ADR-0019 §1; F-CB-1 #452) ---------------------


def _callback_redirect(url: str) -> RedirectResponse:
    """The callback 302 with its cache/referrer hardening (ADR-0019 §1).

    The request URL carried `state`/`code`: `no-store` keeps any intermediary
    or browser cache from retaining the exchange, and `no-referrer` keeps the
    callback URL (query included) out of the Referer header on the follow-up
    navigation to the SPA.
    """
    response = RedirectResponse(url, status_code=status.HTTP_302_FOUND)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _build_oauth_service(
    *,
    session: DbSession,
    settings: SettingsDep,
    state_store: OAuthStateStoreDep,
    token_http: OAuthTokenHttpDep,
    request: Request,
) -> ConnectorOAuthService:
    return ConnectorOAuthService(
        session,
        settings=settings,
        state_store=state_store,
        token_http=token_http,
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )


@router.post("/{source_id}/connect", response_model=SourceConnectResponse)
async def connect_source(
    source_id: UUID,
    request: Request,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    settings: SettingsDep,
    state_store: OAuthStateStoreDep,
    token_http: OAuthTokenHttpDep,
    make_audit_sink: AuditSinkFactory,
) -> SourceConnectResponse:
    """Start (or restart) a managed source's OAuth consent flow (admin only).

    Admin-gated **at action time** in the service (a denial is audited
    ``permission.denied`` before the 403 — INV-5/INV-6). A non-OAuth type is
    **409** ``oauth_not_supported``; a mid-sync source is **409**
    ``not_connectable``; unknown/foreign is **404** (INV-1). The returned URL
    carries only the opaque single-use state handle (ADR-0019 §1).

    ``tenant_id`` both arms the RLS GUC and scopes the durable denial context;
    it comes from the same token-bound principal the service receives.
    """
    service = _build_oauth_service(
        session=session,
        settings=settings,
        state_store=state_store,
        token_http=token_http,
        request=request,
    )
    authorization_url = await service.start_connect(
        source_id,
        principal=principal,
        denials=authenticated_denial_context(
            make_audit_sink,
            tenant_id=tenant_id,
            principal=principal,
            request=request,
        ),
    )
    await session.commit()
    return SourceConnectResponse(authorization_url=authorization_url)


@router.get("/oauth/callback", include_in_schema=True)
async def oauth_callback(
    request: Request,
    session: DbSession,
    settings: SettingsDep,
    state_store: OAuthStateStoreDep,
    token_http: OAuthTokenHttpDep,
    state: Annotated[str | None, Query()] = None,
    code: Annotated[str | None, Query()] = None,
    error: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    """The provider redirect target — state-authenticated, **always 302**.

    No bearer token (a browser redirect): authentication is the opaque
    single-use ``state`` handle, consumed atomically; the service re-authorizes
    from current state and completes (or fail-closes) the flow. Every query
    parameter is syntactically optional — a missing/garbled ``state`` reaches
    the fail-closed handler and yields the generic ``expired`` error redirect,
    never a validation error (the contract's always-302 guarantee). The
    Location target is the frozen ``{return_url}?connect=...`` shape; no token,
    code, or verifier material ever appears in it.
    """
    service = _build_oauth_service(
        session=session,
        settings=settings,
        state_store=state_store,
        token_http=token_http,
        request=request,
    )
    redirect_url = await service.complete_callback(state=state, code=code, error=error)
    try:
        await session.commit()
    except Exception:  # noqa: BLE001 — the 302 guarantee outranks a commit fault
        await session.rollback()
        # The rolled-back flow still gets its tenant-attributed failure audit
        # (INV-6) from the now-clean transaction, inside the service.
        return _callback_redirect(await service.record_route_commit_failure())
    return _callback_redirect(redirect_url)
