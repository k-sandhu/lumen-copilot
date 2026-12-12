"""T1 work lists. Recheck actors and assignments under the list lock (spec 0042)."""

import base64
import hashlib
import hmac
from dataclasses import asdict
from datetime import date, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from app.db.repositories import UserRepository
from app.db.work_tasks import WorkTaskRepository
from app.domain.entities import AuditOutcome
from app.domain.work_tasks import (
    Kind,
    Position,
    Status,
    TaskListDetail,
    TaskListPage,
    TaskListSummary,
    WorkTask,
    WorkTaskPage,
)
from app.services.audit import AuditSink, PermissionDeniedContext, audited_resource


def _check_version(actual: int, expected: int) -> None:
    if expected != actual:
        raise ConflictError(
            "This item has changed. Review the latest version.", code="stale_version"
        )


class WorkTaskService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        actor: UUID,
        denials: PermissionDeniedContext,
        audit: AuditSink,
        cursor_key: bytes,
    ) -> None:
        denials.assert_user(tenant_id, actor)
        self._denials = denials
        self._actor = actor
        self._audit = audit
        self._repo = WorkTaskRepository(session, tenant_id, actor)
        self._users = UserRepository(session, tenant_id)
        self._key = hmac.digest(cursor_key, f"task-page-v1:{tenant_id}:{actor}".encode(), "sha256")

    async def _record(self, action: str, resource_id: UUID) -> None:
        await self._audit.emit(
            action=action,
            actor=self._denials.actor,
            resource_type=action.split(".")[0],
            resource_id=str(resource_id),
            request_id=self._denials.request_id,
            source_ip=self._denials.source_ip,
            outcome=AuditOutcome.ALLOWED,
        )

    def _cursor(self, scope: str, item: TaskListSummary | WorkTask) -> str:
        data = f"{item.created_at.isoformat()}|{item.id}".encode()
        signature = hmac.digest(self._key, scope.encode() + b":" + data, hashlib.sha256)
        return base64.urlsafe_b64encode(signature + data).decode()

    def _after(self, scope: str, cursor: str | None) -> Position | None:
        if cursor is None:
            return None
        try:
            raw = base64.b64decode(cursor, altchars=b"-_", validate=True)
            signature, data = raw[:32], raw[32:]
            expected = hmac.digest(self._key, scope.encode() + b":" + data, hashlib.sha256)
            if (
                not hmac.compare_digest(signature, expected)
                or base64.urlsafe_b64encode(raw).decode() != cursor
            ):
                raise ValueError
            ts, item_id = data.decode().split("|")
            return datetime.fromisoformat(ts), UUID(item_id)
        except ValueError as exc:
            raise ValidationError("Invalid pagination cursor.", code="invalid_cursor") from exc

    async def _check_actor(self) -> None:
        if await self._users.get(self._actor) is None:
            raise NotFoundError()

    async def lists(self, *, limit: int, cursor: str | None) -> TaskListPage:
        await self._check_actor()
        rows = await self._repo.lists(self._after("lists", cursor), limit + 1)
        await self._record("task_list.index", self._actor)
        return TaskListPage(
            rows[:limit], self._cursor("lists", rows[limit - 1]) if len(rows) > limit else None
        )

    async def create_list(self, name: str, kind: Kind) -> TaskListSummary:
        await self._check_actor()
        result = await self._repo.create_list(name, kind)
        await self._record("task_list.create", result.id)
        return result

    async def _visible(self, list_id: UUID, *, write: bool = False) -> TaskListSummary:
        item = await self._repo.lock_list(list_id, write=write)
        if item is None:
            raise NotFoundError()
        return item

    async def _detail(self, item: TaskListSummary) -> TaskListDetail:
        return TaskListDetail(**asdict(item), members=await self._repo.roster(item.id))

    @audited_resource("task_list.read", "task_list", "list_id")
    async def detail(self, list_id: UUID) -> TaskListDetail:
        item = await self._visible(list_id)
        result = await self._detail(item)
        await self._record("task_list.read", list_id)
        return result

    async def _team_owner(self, list_id: UUID, version: int) -> TaskListSummary:
        item = await self._visible(list_id, write=True)
        if item.owner_id != self._actor:
            raise ForbiddenError()
        _check_version(item.version, version)
        if item.kind != "team":
            raise ConflictError("Personal lists cannot be shared.", code="personal_list")
        return item

    @audited_resource("task_list.invite", "task_list", "list_id")
    async def invite(self, list_id: UUID, email: str, version: int) -> TaskListDetail:
        await self._team_owner(list_id, version)
        members = await self._repo.roster(list_id)
        if len(members) >= 100:
            raise ConflictError("This list is full.", code="roster_full")
        user = await self._users.get_by_email(email)
        if user is None:
            raise NotFoundError()
        if any(m.id == user.id for m in members):
            raise ConflictError("This person is already a member.", code="already_member")
        updated = await self._repo.invite(list_id, user.id)
        await self._record("task_list.invite", list_id)
        return await self._detail(updated)

    @audited_resource("task_list.revoke", "task_list", "list_id")
    async def revoke(self, list_id: UUID, member_id: UUID, version: int) -> TaskListDetail:
        await self._team_owner(list_id, version)
        if member_id == self._actor:
            raise ConflictError("The owner must remain on the list.", code="owner_required")
        await self._member(list_id, member_id)
        updated = await self._repo.revoke(list_id, member_id)
        await self._record("task_list.revoke", list_id)
        return await self._detail(updated)

    async def _member(self, list_id: UUID, user_id: UUID) -> None:
        if not any(member.id == user_id for member in await self._repo.roster(list_id)):
            raise NotFoundError()

    @audited_resource("task.index", "task_list", "list_id")
    async def tasks(
        self, list_id: UUID, *, limit: int, cursor: str | None, mine: bool, status: Status
    ) -> WorkTaskPage:
        await self._visible(list_id)
        scope = f"{list_id}:{mine}:{status}"
        rows = await self._repo.tasks(
            list_id, mine=mine, status=status, limit=limit + 1, after=self._after(scope, cursor)
        )
        await self._record("task.index", list_id)
        return WorkTaskPage(
            rows[:limit], self._cursor(scope, rows[limit - 1]) if len(rows) > limit else None
        )

    @audited_resource("task.create", "task_list", "list_id")
    async def create_task(
        self,
        list_id: UUID,
        *,
        title: str,
        notes: str,
        assignee_id: UUID | None,
        due_date: date | None,
    ) -> WorkTask:
        item = await self._visible(list_id, write=True)
        target = assignee_id or self._actor
        if target != self._actor:
            if item.owner_id != self._actor:
                raise ForbiddenError()
            await self._member(list_id, target)
        task = await self._repo.create_task(
            list_id, title=title, notes=notes, due_date=due_date, assignee_id=target
        )
        await self._record("task.create", task.id)
        return task

    async def _task(self, list_id: UUID, task_id: UUID) -> WorkTask:
        task = await self._repo.task(list_id, task_id)
        if task is None:
            raise NotFoundError()
        return task

    @audited_resource("task.read", "task", "task_id")
    async def get_task(self, list_id: UUID, task_id: UUID) -> WorkTask:
        await self._visible(list_id)
        task = await self._task(list_id, task_id)
        await self._record("task.read", task_id)
        return task

    @audited_resource("task.update", "task", "task_id")
    async def edit(
        self,
        list_id: UUID,
        task_id: UUID,
        *,
        version: int,
        title: str | None,
        notes: str | None,
        assignee_id: UUID | None,
        due_date: date | None,
        set_due: bool,
        done: bool | None,
    ) -> WorkTask:
        item = await self._visible(list_id, write=True)
        task = await self._task(list_id, task_id)
        target = assignee_id or task.assignee_id
        if item.owner_id != self._actor and (
            task.assignee_id != self._actor or target != self._actor
        ):
            raise ForbiddenError()
        _check_version(task.version, version)
        if target != task.assignee_id:
            await self._member(list_id, target)
        result = await self._repo.update_task(
            task,
            title=title if title is not None else task.title,
            notes=notes if notes is not None else task.notes,
            assignee_id=target,
            due_date=due_date if set_due else task.due_date,
            done=done if done is not None else task.completed_at is not None,
        )
        await self._record("task.update", task_id)
        return result
