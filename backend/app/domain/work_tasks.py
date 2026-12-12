"""Work items are independent of scheduled runs and never grant source access."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal
from uuid import UUID

type Kind = Literal["personal", "team"]
type Status = Literal["all", "open", "done"]
type Position = tuple[datetime, UUID]


@dataclass(frozen=True, slots=True)
class TaskMember:
    id: UUID
    email: str


@dataclass(frozen=True, slots=True)
class TaskListSummary:
    id: UUID
    owner_id: UUID
    kind: Kind
    name: str
    version: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class TaskListDetail(TaskListSummary):
    members: list[TaskMember]


@dataclass(frozen=True, slots=True)
class WorkTask:
    id: UUID
    list_id: UUID
    title: str
    notes: str
    due_date: date | None
    assignee_id: UUID
    completed_at: datetime | None
    version: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class TaskListPage:
    items: list[TaskListSummary]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class WorkTaskPage:
    items: list[WorkTask]
    next_cursor: str | None
