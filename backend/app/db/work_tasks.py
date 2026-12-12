"""Scoped task persistence. Serialize writes and protect roster reads on the list row."""

from datetime import UTC, date, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import Select, delete, exists, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import TaskList, TaskListMember, User
from app.db.models import WorkTask as Task
from app.domain.work_tasks import (
    Kind,
    Position,
    Status,
    TaskListSummary,
    TaskMember,
    WorkTask,
)


def _utc(value: datetime) -> datetime:
    """SQLite round trips UTC values without the timezone."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _summary(row: TaskList) -> TaskListSummary:
    return TaskListSummary(
        row.id, row.owner_id, cast(Kind, row.kind), row.name, row.version, _utc(row.created_at)
    )


def _task(row: Task) -> WorkTask:
    return WorkTask(
        row.id,
        row.list_id,
        row.title,
        row.notes,
        row.due_date,
        row.assignee_id,
        _utc(row.completed_at) if row.completed_at is not None else None,
        row.version,
        _utc(row.created_at),
        _utc(row.updated_at),
    )


class WorkTaskRepository:
    def __init__(self, session: AsyncSession, tenant_id: UUID, actor: UUID) -> None:
        self.session = session
        self.tenant = tenant_id
        self.actor = actor

    def _visible(self) -> Select[tuple[TaskList]]:
        return select(TaskList).where(
            TaskList.tenant_id == self.tenant,
            exists().where(
                TaskListMember.tenant_id == self.tenant,
                TaskListMember.list_id == TaskList.id,
                TaskListMember.user_id == self.actor,
                User.id == TaskListMember.user_id,
                User.tenant_id == self.tenant,
            ),
            (TaskList.kind == "team") | (TaskList.owner_id == self.actor),
        )

    async def lists(self, after: Position | None, limit: int) -> list[TaskListSummary]:
        stmt = self._visible()
        if after:
            stmt = stmt.where(tuple_(TaskList.created_at, TaskList.id) < after)
        rows = await self.session.scalars(
            stmt.order_by(TaskList.created_at.desc(), TaskList.id.desc()).limit(limit)
        )
        return [_summary(row) for row in rows]

    async def create_list(self, name: str, kind: Kind) -> TaskListSummary:
        row = TaskList(
            tenant_id=self.tenant,
            owner_id=self.actor,
            name=name,
            kind=kind,
            created_at=datetime.now(UTC),
        )
        self.session.add(row)
        await self.session.flush()
        self.session.add(TaskListMember(tenant_id=self.tenant, list_id=row.id, user_id=self.actor))
        await self.session.flush()
        return _summary(row)

    async def lock_list(self, list_id: UUID, *, write: bool) -> TaskListSummary | None:
        # After waiting for a concurrent writer, recheck membership with a
        # fresh READ COMMITTED snapshot before loading any content.
        stmt = self._visible().where(TaskList.id == list_id)
        row = await self.session.scalar(stmt.with_for_update(read=not write))
        if row is None:
            return None
        if await self.session.scalar(stmt.with_only_columns(TaskList.id)) is None:
            return None
        return _summary(row)

    async def roster(self, list_id: UUID) -> list[TaskMember]:
        stmt = (
            select(User.id, User.email)
            .join(TaskListMember, User.id == TaskListMember.user_id)
            .where(
                TaskListMember.tenant_id == self.tenant,
                TaskListMember.list_id == list_id,
                User.tenant_id == self.tenant,
            )
            .order_by(User.email, User.id)
            .limit(100)
        )
        return [TaskMember(user_id, email) for user_id, email in await self.session.execute(stmt)]

    async def _bump(self, list_id: UUID) -> TaskListSummary:
        stmt = (
            update(TaskList)
            .where(TaskList.tenant_id == self.tenant, TaskList.id == list_id)
            .values(version=TaskList.version + 1)
            .returning(TaskList)
        )
        return _summary((await self.session.scalars(stmt)).one())

    async def invite(self, list_id: UUID, user_id: UUID) -> TaskListSummary:
        self.session.add(TaskListMember(tenant_id=self.tenant, list_id=list_id, user_id=user_id))
        await self.session.flush()
        return await self._bump(list_id)

    async def revoke(self, list_id: UUID, user_id: UUID) -> TaskListSummary:
        await self.session.execute(
            update(Task)
            .where(
                Task.tenant_id == self.tenant,
                Task.list_id == list_id,
                Task.assignee_id == user_id,
            )
            .values(assignee_id=self.actor, version=Task.version + 1)
        )
        await self.session.execute(
            delete(TaskListMember).where(
                TaskListMember.tenant_id == self.tenant,
                TaskListMember.list_id == list_id,
                TaskListMember.user_id == user_id,
            )
        )
        return await self._bump(list_id)

    def _tasks(self, list_id: UUID) -> Select[tuple[Task]]:
        return select(Task).where(
            Task.tenant_id == self.tenant,
            Task.list_id == list_id,
            exists().where(User.tenant_id == self.tenant, User.id == Task.assignee_id),
        )

    async def tasks(
        self, list_id: UUID, *, mine: bool, status: Status, after: Position | None, limit: int
    ) -> list[WorkTask]:
        stmt = self._tasks(list_id)
        if mine:
            stmt = stmt.where(Task.assignee_id == self.actor)
        if status != "all":
            stmt = stmt.where(
                Task.completed_at.is_(None) if status == "open" else Task.completed_at.is_not(None)
            )
        if after:
            stmt = stmt.where(tuple_(Task.created_at, Task.id) < after)
        rows = await self.session.scalars(
            stmt.order_by(Task.created_at.desc(), Task.id.desc()).limit(limit)
        )
        return [_task(row) for row in rows]

    async def task(self, list_id: UUID, task_id: UUID) -> WorkTask | None:
        row = await self.session.scalar(self._tasks(list_id).where(Task.id == task_id))
        return _task(row) if row else None

    async def create_task(
        self, list_id: UUID, *, title: str, notes: str, assignee_id: UUID, due_date: date | None
    ) -> WorkTask:
        row = Task(
            tenant_id=self.tenant,
            list_id=list_id,
            assignee_id=assignee_id,
            title=title,
            notes=notes,
            due_date=due_date,
            created_at=datetime.now(UTC),
        )
        self.session.add(row)
        await self.session.flush()
        return _task(row)

    async def update_task(
        self,
        task: WorkTask,
        *,
        title: str,
        notes: str,
        assignee_id: UUID,
        due_date: date | None,
        done: bool,
    ) -> WorkTask:
        stmt = (
            update(Task)
            .where(
                Task.tenant_id == self.tenant,
                Task.list_id == task.list_id,
                Task.id == task.id,
                Task.version == task.version,
            )
            .values(
                title=title,
                notes=notes,
                assignee_id=assignee_id,
                due_date=due_date,
                completed_at=(task.completed_at or func.now()) if done else None,
                version=Task.version + 1,
            )
            .returning(Task)
        )
        return _task(
            (await self.session.scalars(stmt.execution_options(populate_existing=True))).one()
        )
