"""Personal and shared task list operations (spec 0042)."""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from app.api.deps import (
    AuditSinkFactory,
    CurrentTenant,
    CurrentUser,
    DbSession,
    SettingsDep,
    authenticated_denial_context,
)
from app.domain.work_tasks import (
    Kind,
    Status,
    TaskListDetail,
    TaskListPage,
    TaskListSummary,
    WorkTask,
    WorkTaskPage,
)
from app.services.work_tasks import WorkTaskService

router = APIRouter(prefix="/task-lists", tags=["tasks"])
Limit = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[str | None, Query(min_length=1, max_length=512)]
Version = Annotated[int, Field(ge=1, strict=True)]
Title = Annotated[str, Field(min_length=1, max_length=240)]
Notes = Annotated[str, Field(max_length=4000)]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    @field_validator("*", mode="before")
    @classmethod
    def reject_nul(cls, value: object) -> object:
        if isinstance(value, str) and "\x00" in value:
            raise ValueError("Null characters are not allowed.")
        return value


class TaskListCreate(Payload):
    name: str = Field(min_length=1, max_length=100)
    kind: Kind


class TaskMemberInvite(Payload):
    email: str = Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
    version: Version


class TaskFields(Payload):
    assignee_id: UUID | None = None
    due_date: date | None = None

    @field_validator("due_date", mode="before")
    @classmethod
    def calendar_date(cls, value: object) -> object:
        if value is not None and (
            not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)
        ):
            raise ValueError("Use a calendar date.")
        return value

    @model_validator(mode="after")
    def only_date_can_be_cleared(self) -> TaskFields:
        if any(getattr(self, key) is None and key != "due_date" for key in self.model_fields_set):
            raise ValueError("Only the due date can be set to null.")
        return self


class WorkTaskCreate(TaskFields):
    title: Title
    notes: Notes = ""


class WorkTaskUpdate(TaskFields):
    version: Version
    title: Title | None = None
    notes: Notes | None = None
    done: StrictBool | None = None

    @model_validator(mode="after")
    def check_edit(self) -> WorkTaskUpdate:
        if not self.model_fields_set - {"version"}:
            raise ValueError("Choose at least one change.")
        return self


async def _service(
    request: Request,
    response: Response,
    session: DbSession,
    principal: CurrentUser,
    tenant_id: CurrentTenant,
    make_audit_sink: AuditSinkFactory,
    settings: SettingsDep,
) -> WorkTaskService:
    response.headers["Cache-Control"] = "private, no-store"
    return WorkTaskService(
        session,
        tenant_id=tenant_id,
        actor=principal.user_id,
        audit=make_audit_sink(tenant_id),
        cursor_key=settings.jwt_secret.encode(),
        denials=authenticated_denial_context(
            make_audit_sink, tenant_id=tenant_id, principal=principal, request=request
        ),
    )


Service = Annotated[WorkTaskService, Depends(_service)]


@router.get("", operation_id="listTaskLists")
async def list_task_lists(
    service: Service, session: DbSession, limit: Limit = 20, cursor: Cursor = None
) -> TaskListPage:
    result = await service.lists(limit=limit, cursor=cursor)
    await session.commit()
    return result


@router.post("", operation_id="createTaskList", status_code=201)
async def create_task_list(
    body: TaskListCreate, service: Service, session: DbSession
) -> TaskListSummary:
    result = await service.create_list(body.name, body.kind)
    await session.commit()
    return result


@router.get("/{list_id}", operation_id="getTaskList")
async def get_task_list(list_id: UUID, service: Service, session: DbSession) -> TaskListDetail:
    result = await service.detail(list_id)
    await session.commit()
    return result


@router.post("/{list_id}/members", operation_id="inviteTaskMember")
async def invite_task_member(
    list_id: UUID, body: TaskMemberInvite, service: Service, session: DbSession
) -> TaskListDetail:
    result = await service.invite(list_id, body.email, body.version)
    await session.commit()
    return result


@router.delete("/{list_id}/members/{member_id}", operation_id="removeTaskMember")
async def remove_task_member(
    list_id: UUID,
    member_id: UUID,
    version: Annotated[int, Query(ge=1)],
    service: Service,
    session: DbSession,
) -> TaskListDetail:
    result = await service.revoke(list_id, member_id, version)
    await session.commit()
    return result


@router.get("/{list_id}/tasks", operation_id="listWorkTasks")
async def list_work_tasks(
    list_id: UUID,
    service: Service,
    session: DbSession,
    mine: bool = False,
    status: Status = "all",
    limit: Limit = 20,
    cursor: Cursor = None,
) -> WorkTaskPage:
    result = await service.tasks(list_id, limit=limit, cursor=cursor, mine=mine, status=status)
    await session.commit()
    return result


@router.post("/{list_id}/tasks", operation_id="createWorkTask", status_code=201)
async def create_work_task(
    list_id: UUID, body: WorkTaskCreate, service: Service, session: DbSession
) -> WorkTask:
    result = await service.create_task(
        list_id,
        title=body.title,
        notes=body.notes,
        assignee_id=body.assignee_id,
        due_date=body.due_date,
    )
    await session.commit()
    return result


@router.get("/{list_id}/tasks/{task_id}", operation_id="getWorkTask")
async def get_work_task(
    list_id: UUID, task_id: UUID, service: Service, session: DbSession
) -> WorkTask:
    result = await service.get_task(list_id, task_id)
    await session.commit()
    return result


@router.patch("/{list_id}/tasks/{task_id}", operation_id="updateWorkTask")
async def update_work_task(
    list_id: UUID, task_id: UUID, body: WorkTaskUpdate, service: Service, session: DbSession
) -> WorkTask:
    result = await service.edit(
        list_id,
        task_id,
        version=body.version,
        title=body.title,
        notes=body.notes,
        assignee_id=body.assignee_id,
        due_date=body.due_date,
        set_due="due_date" in body.model_fields_set,
        done=body.done,
    )
    await session.commit()
    return result
