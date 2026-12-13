"""Private, single-read database turns for chat (spec 0044, ADR-0037/0040)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from time import time
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict

from app.auth import Principal
from app.core.errors import AppError, DependencyError, ForbiddenError, NotFoundError
from app.db.repositories import TenantToolPolicyRepository, ToolInvocationRepository
from app.db.tenant_context import bind_tenant
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AuditOutcome
from app.domain.llm import ToolCall
from app.domain.tools import ERROR_NOT_PERMITTED, ERROR_TOOL_ERROR, ToolHandlerResult
from app.domain.ui_blocks import UiBlockCitationRef, UiBlockDatasetRef
from app.retrieval import RetrievalService
from app.services.audit import PermissionDeniedContext, audited_resource
from app.services.database_workspace import DatabaseWorkspace
from app.services.direct_postgres_service import DirectQueryPage
from app.services.secrets_service import ChatSnapshotCipher
from app.services.tool_policy_service import effective_tool_decision
from app.services.tools.builtins.governed_sql import EXECUTE, PLAN
from app.services.tools.runner import ToolRunner
from app.services.tools.types import ToolContext

type Parameters = dict[str, str | int | bool]
type Value = str | bool | None


@dataclass(frozen=True, slots=True)
class GovernedResult:
    page: DirectQueryPage
    citations: tuple[UiBlockCitationRef, ...]
    snapshot: str


class _Snapshot(BaseModel):
    """One encrypted page. No cursor, SQL, parameters or model-generated text."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    connection: str
    view: str
    binding: str
    expires: float
    execution: UUID
    dataset: UiBlockDatasetRef
    fields: tuple[UUID, ...]
    columns: tuple[str, ...]
    rows: tuple[tuple[Value, ...], ...]

    def citation(self, row: int, field: int) -> UiBlockCitationRef:
        return UiBlockCitationRef(
            kind="dataset_cell",
            ref_id=self.execution,
            dataset_ref=self.dataset,
            row_index=row,
            field_id=self.fields[field],
            handle=f"Q{1+row*len(self.fields)+field}",
        )

    def project(self, ref: UiBlockCitationRef) -> tuple[str, Value]:
        row = ref.row_index
        if row is None or not 0 <= row < len(self.rows) or ref.field_id not in self.fields:
            raise NotFoundError()
        field = self.fields.index(ref.field_id)
        if ref != self.citation(row, field):
            raise NotFoundError()
        return self.columns[field], self.rows[row][field]


class AgentGovernedSql:
    """The private lead assistant lane. Only opaque evidence leaves a tool span."""

    def __init__(
        self,
        workspace: DatabaseWorkspace,
        denials: PermissionDeniedContext,
        retrieval: RetrievalService,
    ) -> None:
        self._workspace = workspace
        self._denials = denials
        self._retrieval = retrieval
        actor = workspace.principal
        denials.assert_user(actor.tenant_id, actor.user_id)
        self._cipher = ChatSnapshotCipher(workspace.settings, actor.tenant_id, actor.user_id)

    async def _policy(self, name: str) -> None:
        workspace = self._workspace
        policy = await TenantToolPolicyRepository(
            workspace.session, workspace.principal.tenant_id
        ).get_by_tool(name)
        decision = effective_tool_decision(
            tool_name=name, override=policy, registry_requires_approval=False
        )
        if not decision.enabled or decision.requires_approval:
            raise ForbiddenError()

    async def _dispatch[T](self, name: str, work: Callable[[], Awaitable[T]]) -> T:
        """Keep private inputs and output separate from the traceable ToolResult."""
        w = self._workspace
        actor = w.principal
        completed: list[T] = []
        failure: AppError | None = None

        async def invoke(tool: str, principal: Principal) -> ToolHandlerResult:
            nonlocal failure
            if tool != name or actor != principal or completed:
                return ToolHandlerResult(
                    ok=False, error=ERROR_NOT_PERMITTED, content="Unavailable."
                )
            try:
                await self._policy(name)
                output = await work()
            except AppError as exc:
                failure = exc
                return ToolHandlerResult(
                    ok=False, error=ERROR_TOOL_ERROR, content="Database request withheld."
                )
            finally:
                # Governor admission and settlement commit and clear the RLS binding.
                await bind_tenant(w.session, actor.tenant_id)
            completed.append(output)
            if isinstance(output, GovernedResult):
                return ToolHandlerResult(
                    content="Read completed. Inspect the cited cells in the private turn.",
                    payload={
                        "citations": [
                            ref.model_dump(mode="json", exclude_none=True)
                            for ref in output.citations
                        ]
                    },
                )
            return ToolHandlerResult(content="Draft ready for review.")

        runner = ToolRunner(
            allowed=frozenset({name}),
            invocations=ToolInvocationRepository(w.session, actor.tenant_id),
            audit=w.audit,
            actor=AuditActor.user(actor.user_id),
            request_id=w.request_id,
            source_ip=w.source_ip,
        )
        try:
            result = await runner.run(
                call=ToolCall(id=uuid4().hex, name=name, arguments={}),
                context=ToolContext(
                    principal=actor, retrieval=self._retrieval, governed_sql=invoke
                ),
            )
        except asyncio.CancelledError:
            await w.session.commit()
            await self._audit(AuditAction.ANSWER_CANCELLED, name)
            raise
        # ToolRunner writes the T0 audit pair and trace in the caller transaction.
        await w.session.commit()
        await bind_tenant(w.session, actor.tenant_id)
        if failure:
            raise failure
        if not result.ok or len(completed) != 1:
            raise DependencyError("Database request unavailable.")
        return completed[0]

    async def _audit(self, action: AuditAction, resource: str) -> None:
        w = self._workspace
        await w.audit.emit(
            action=action,
            actor=AuditActor.user(w.principal.user_id),
            resource_type="dataset_cell",
            resource_id=resource,
            outcome=AuditOutcome.ALLOWED,
            request_id=w.request_id,
            source_ip=w.source_ip,
            durable=True,
        )

    @audited_resource("database.chat.plan", "database_view", None)
    async def plan(self, connection: str, view: str, question: str) -> tuple[str, Parameters]:
        async def draft() -> tuple[str, Parameters]:
            return await self._workspace.plan(connection=connection, view=view, question=question)

        return await self._dispatch(PLAN, draft)

    @audited_resource("database.chat.run", "database_view", None)
    async def run(
        self, connection: str, view: str, statement: str, parameters: Parameters, operation_id: UUID
    ) -> GovernedResult:
        w = self._workspace

        async def execute() -> GovernedResult:
            binding, limit = await w.evidence_scope(connection, view)
            page = await w.query(
                connection=connection,
                view=view,
                statement=statement,
                parameters=parameters,
                limit=limit,
                cursor=None,
                operation_id=operation_id,
            )
            if (
                (page.evidence.connection, page.evidence.view) != (connection, view)
                or len(page.rows) > limit
                or any(len(row) != len(page.columns) for row in page.rows)
            ):
                raise NotFoundError()
            snapshot = _Snapshot(
                connection=connection,
                view=view,
                binding=binding,
                expires=time() + 300,
                execution=page.evidence.id,
                dataset=UiBlockDatasetRef(dataset_id=uuid4(), revision_id=uuid4()),
                fields=tuple(uuid4() for _ in page.columns),
                columns=tuple(c.name for c in page.columns),
                rows=tuple(
                    tuple(v if v is None or isinstance(v, bool) else str(v) for v in row)
                    for row in page.rows
                ),
            )
            sealed = self._cipher.seal(snapshot.model_dump_json())
            if len(sealed) > 1048576:
                raise DependencyError("Database result exceeds the evidence budget.")
            refs = tuple(
                snapshot.citation(r, c)
                for r in range(len(page.rows))
                for c in range(len(page.columns))
            )
            return GovernedResult(replace(page, next_cursor=None), refs, sealed)

        result = await self._dispatch(EXECUTE, execute)
        await self._authorize(result.snapshot, AuditAction.ANSWER_GENERATED)
        return result

    async def _authorize(
        self, token: str, action: AuditAction, citation: UiBlockCitationRef | None = None
    ) -> _Snapshot:
        """Shared final release check for initial render and all subsequent projections."""
        snapshot = _Snapshot.model_validate_json(self._cipher.open(token))
        if citation is not None:
            snapshot.project(citation)
        try:
            await self._policy(EXECUTE)
        except ForbiddenError:
            raise NotFoundError() from None
        current, _ = await self._workspace.evidence_scope(snapshot.connection, snapshot.view)
        if snapshot.binding != current or snapshot.expires <= time():
            raise NotFoundError()
        await self._audit(action, str(snapshot.execution))
        return snapshot

    @audited_resource("database.chat.cell", "dataset_cell", None)
    async def cell(self, snapshot: str, citation: UiBlockCitationRef) -> tuple[str, Value]:
        page = await self._authorize(snapshot, AuditAction.RETRIEVAL_QUERY, citation)
        return page.project(citation)
