"""Authenticated database workspace, spec 0044."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from datetime import UTC, datetime
from time import monotonic
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    SettingsDep,
    authenticated_denial_context,
    extract_request_id,
    require_roles,
)
from app.api.v1.search import RetrievalDep
from app.core.errors import DependencyError
from app.domain.direct_query import ColumnType
from app.domain.entities import Role
from app.domain.ui_blocks import MAX_ROW_INDEX, UiBlockCitationRef
from app.services.agent_governed_sql import AgentGovernedSql
from app.services.database_workspace import DatabaseWorkspace
from app.services.direct_postgres_service import DirectQueryPage

router = APIRouter(prefix="/database", tags=["sources"])
Alias = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")]
Key = Annotated[str, Field(pattern=r"^[a-z_][a-z_0-9]{0,39}$")]
Value = (
    Annotated[str, Field(max_length=4096)]
    | Annotated[int, Field(ge=-9007199254740991, le=9007199254740991)]
    | bool
)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Scope(_Body):
    connection: Alias
    view: Alias


class DatabaseQuestion(_Scope):
    question: str = Field(min_length=1, max_length=2000)


class DatabaseDraft(_Scope):
    statement: str = Field(min_length=1, max_length=2048)
    parameters: dict[Key, Value] = Field(max_length=8)


UUIDText = Annotated[
    str,
    Field(
        pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$",
        json_schema_extra={"format": "uuid"},
    ),
]


class DatabaseCancel(_Body):
    operation_id: UUIDText


class DatabaseCancellation(_Body):
    status: str


class DatabaseControlChange(_Body):
    connection: Alias
    revision: int = Field(ge=0, le=9007199254740991)
    paused: bool


class DatabaseControl(DatabaseControlChange):
    active: int
    waiting: int


class DatabaseControls(_Body):
    sources: list[DatabaseControl]


class DatabaseQuery(DatabaseDraft):
    operation_id: UUIDText | None = None
    limit: int | None = Field(default=None, ge=1, le=100)
    cursor: str | None = Field(default=None, min_length=1, max_length=512)

    @model_validator(mode="after")
    def optional_not_null(self) -> Self:
        for key in ("limit", "cursor", "operation_id"):
            if key in self.model_fields_set and getattr(self, key) is None:
                raise ValueError("Omit unused options.")
        return self


class DatabaseOutput(_Body):
    name: str
    kind: ColumnType
    unit: str | None
    precision: int | None


class DatabaseColumn(DatabaseOutput):
    label: str
    filterable: bool
    orderable: bool
    aggregatable: bool


class DatabaseView(_Body):
    view: str
    label: str
    columns: list[DatabaseColumn]


class DatabaseSource(_Body):
    connection: str
    label: str
    max_rows: int
    views: list[DatabaseView]


class DatabaseCatalog(_Body):
    sources: list[DatabaseSource]


class DatabaseEvidence(_Scope):
    id: UUID
    occurred_at: datetime


class DatabasePage(_Body):
    columns: list[DatabaseOutput]
    rows: list[list[str | bool | None]]
    evidence: DatabaseEvidence
    display_timezone: str
    elapsed_ms: int
    completed_at: datetime
    truncated: bool
    next_cursor: str | None


class ChatSqlRun(DatabaseDraft):
    operation_id: UUIDText


class _DatasetRevision(_Body):
    dataset_id: UUIDText
    revision_id: UUIDText


class _DatasetCell(_Body):
    """Only the snake_case dataset_cell subset of the shared UI citation is valid here."""

    kind: Literal["dataset_cell"]
    handle: str = Field(pattern=r"^[SQRAWL][1-9][0-9]*$", max_length=32)
    ref_id: UUIDText
    dataset_ref: _DatasetRevision
    row_index: int = Field(ge=0, le=MAX_ROW_INDEX)
    field_id: UUIDText


Snapshot = Annotated[str, Field(min_length=1, max_length=1_048_576)]


class ChatSqlResult(_Body):
    page: DatabasePage
    citations: list[_DatasetCell] = Field(max_length=160)
    snapshot: Snapshot


class ChatSqlOpen(_Body):
    snapshot: Snapshot
    citation: _DatasetCell


class ChatSqlCell(_Body):
    citation: _DatasetCell
    column: str
    value: str | bool | None


def _workspace(
    request: Request,
    principal: CurrentUser,
    tenant: CurrentTenant,
    session: DbSession,
    settings: SettingsDep,
    make_audit_sink: AuditSinkFactory,
) -> DatabaseWorkspace:
    return DatabaseWorkspace(
        principal=principal,
        session=session,
        settings=settings,
        audit=make_audit_sink(tenant),
        request_id=extract_request_id(request) or "unknown",
        source_ip=request.client.host if request.client else "unknown",
    )


Workspace = Annotated[DatabaseWorkspace, Depends(_workspace)]


def _governed_sql(
    request: Request,
    workspace: Workspace,
    tenant: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    retrieval: RetrievalDep,
) -> AgentGovernedSql:
    return AgentGovernedSql(
        workspace=workspace,
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant, principal=workspace.principal, request=request
        ),
        retrieval=retrieval,
    )


GovernedSql = Annotated[AgentGovernedSql, Depends(_governed_sql)]


def _label(alias: str) -> str:
    return alias.replace("_", " ").capitalize()


async def _until_disconnect[T](request: Request, work: Coroutine[Any, Any, T]) -> T:
    """Only called after FastAPI consumes the POST body. Always join both tasks."""

    async def disconnected() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            continue

    operation = asyncio.create_task(work)
    watcher = asyncio.create_task(disconnected())
    try:
        done, _ = await asyncio.wait((operation, watcher), return_when=asyncio.FIRST_COMPLETED)
        if watcher in done:
            raise DependencyError("Database request stopped.", code="database_disconnected")
        return operation.result()
    finally:
        for task in (operation, watcher):
            if not task.done():
                task.cancel()
        interrupted = False
        while not operation.done() or not watcher.done():
            try:
                await asyncio.wait((operation, watcher))
            except asyncio.CancelledError:
                interrupted = True
        for task in (operation, watcher):
            if not task.cancelled():
                task.exception()
        if interrupted:
            raise asyncio.CancelledError()


@router.get("/catalog", operation_id="listDatabaseSources")
async def list_database_sources(service: Workspace) -> DatabaseCatalog:
    sources = await service.catalog()
    return DatabaseCatalog(
        sources=[
            DatabaseSource(
                connection=s.alias,
                label=_label(s.alias),
                max_rows=s.max_rows,
                views=[
                    DatabaseView(
                        view=v.alias,
                        label=_label(v.alias),
                        columns=[
                            DatabaseColumn(
                                name=c.alias,
                                label=_label(c.alias),
                                kind=c.kind,
                                unit=c.unit,
                                precision=c.precision,
                                filterable=c.filterable,
                                orderable=c.orderable,
                                aggregatable=c.aggregatable,
                            )
                            for c in v.columns
                        ],
                    )
                    for v in s.views
                ],
            )
            for s in sources
        ]
    )


@router.post("/plan", operation_id="planDatabaseQuery")
async def plan_database_query(
    request: Request,
    body: DatabaseQuestion,
    service: Workspace,
) -> DatabaseDraft:
    statement, parameters = await _until_disconnect(
        request,
        service.plan(connection=body.connection, view=body.view, question=body.question),
    )
    return DatabaseDraft(
        connection=body.connection, view=body.view, statement=statement, parameters=parameters
    )


@router.post("/query", operation_id="runDatabaseQuery")
async def run_database_query(
    request: Request,
    body: DatabaseQuery,
    service: Workspace,
) -> DatabasePage:
    started = monotonic()
    page = await _until_disconnect(
        request,
        service.query(
            connection=body.connection,
            view=body.view,
            statement=body.statement,
            parameters=body.parameters,
            limit=body.limit,
            cursor=body.cursor,
            operation_id=UUID(body.operation_id) if body.operation_id else None,
        ),
    )
    return _database_page(page, started)


def _database_page(page: DirectQueryPage, started: float) -> DatabasePage:
    return DatabasePage(
        columns=[DatabaseOutput.model_validate(c, from_attributes=True) for c in page.columns],
        rows=[
            [value if value is None or isinstance(value, bool) else str(value) for value in row]
            for row in page.rows
        ],
        evidence=DatabaseEvidence.model_validate(page.evidence, from_attributes=True),
        elapsed_ms=round((monotonic() - started) * 1000),
        completed_at=datetime.now(UTC),
        display_timezone=page.display_timezone,
        truncated=page.truncated,
        next_cursor=page.next_cursor,
    )


@router.post("/chat/plan", operation_id="planGovernedSql")
async def plan_governed_sql(
    request: Request, body: DatabaseQuestion, service: GovernedSql
) -> DatabaseDraft:
    statement, parameters = await _until_disconnect(
        request,
        service.plan(connection=body.connection, view=body.view, question=body.question),
    )
    return DatabaseDraft(
        connection=body.connection, view=body.view, statement=statement, parameters=parameters
    )


@router.post("/chat/run", operation_id="executeGovernedSql")
async def execute_governed_sql(
    request: Request, body: ChatSqlRun, service: GovernedSql
) -> ChatSqlResult:
    started = monotonic()
    result = await _until_disconnect(
        request,
        service.run(
            connection=body.connection,
            view=body.view,
            statement=body.statement,
            parameters=body.parameters,
            operation_id=UUID(body.operation_id),
        ),
    )
    return ChatSqlResult(
        page=_database_page(result.page, started),
        citations=[
            _DatasetCell.model_validate(ref.model_dump(mode="json", exclude_none=True))
            for ref in result.citations
        ],
        snapshot=result.snapshot,
    )


@router.post("/chat/cell", operation_id="openGovernedCell")
async def open_governed_cell(
    request: Request, body: ChatSqlOpen, service: GovernedSql
) -> ChatSqlCell:
    citation = UiBlockCitationRef.model_validate(body.citation.model_dump())
    column, value = await _until_disconnect(
        request, service.cell(snapshot=body.snapshot, citation=citation)
    )
    return ChatSqlCell(citation=body.citation, column=column, value=value)


@router.post("/cancel", operation_id="cancelDatabaseQuery")
async def cancel_database_query(body: DatabaseCancel, service: Workspace) -> DatabaseCancellation:
    return DatabaseCancellation(status=await service.governor().cancel(UUID(body.operation_id)))


@router.get(
    "/controls",
    operation_id="listDatabaseControls",
    dependencies=[Depends(require_roles(Role.ADMIN))],
)
async def list_database_controls(service: Workspace) -> DatabaseControls:
    return DatabaseControls(
        sources=[
            DatabaseControl.model_validate(item, from_attributes=True)
            for item in await service.governor().controls()
        ]
    )


@router.patch(
    "/controls",
    operation_id="changeDatabaseControl",
    dependencies=[Depends(require_roles(Role.ADMIN))],
)
async def change_database_control(
    body: DatabaseControlChange, service: Workspace
) -> DatabaseControl:
    result = await service.governor().controls(body.connection, body.paused, body.revision)
    return DatabaseControl.model_validate(result[0], from_attributes=True)
