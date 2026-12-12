"""Draft one governed read for the dedicated database workspace."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from typing import TYPE_CHECKING, cast

from app.core.errors import DependencyError, ForbiddenError, ValidationError
from app.db.repositories import TenantToolPolicyRepository
from app.domain.direct_query import MAX_FILTERS, MAX_STATEMENT_LENGTH, Column
from app.domain.llm import ChatMessage, Role, StreamEvent, ToolCall, ToolSpec
from app.llm.gateway import LLMGateway
from app.observability.telemetry import suppress_sensitive_traces
from app.services.models_service import ChatModelService
from app.services.tool_policy_service import DATABASE_DRAFT_TOOL, effective_tool_decision

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.auth.principal import Principal
    from app.core.config import Settings

_PARAMETER_NAME = re.compile(r"[a-z_][a-z0-9_]{0,39}")
_SAFE_INTEGER = 9_007_199_254_740_991
_MAX_PARAMETER_BYTES = 4096
_MAX_PARAMETER_OBJECT_CHARS = 32_768
_MAX_PLANNER_SECONDS = 10.0
_MAX_PLANNER_TOKENS = 1024

_DRAFT_TOOL = ToolSpec(
    name=DATABASE_DRAFT_TOOL,
    description="Propose one read-only SELECT and its parameters for the user to review.",
    parameters={
        "type": "object",
        "additionalProperties": False,
        "required": ["statement", "parameters_json"],
        "properties": {
            "statement": {"type": "string", "description": "One logical SELECT statement."},
            "parameters_json": {
                "type": "string",
                "description": "A JSON object as text, keyed by lowercase SQL parameter names.",
            },
        },
    },
)

_PLANNER_PROMPT = """Draft one governed PostgreSQL read for explicit user review. Call only
`draft_database_query` once and only if the request fits the allowed view and columns below.
Use one SELECT with explicit logical projections and FROM the selected logical view. Never use
joins, comments, subqueries, extra statements, a bare wildcard, or non-read requests. Filter
with AND, comparisons to lowercase named parameters like :threshold, IS NULL or IS NOT NULL.
Group or order only by columns marked orderable. COUNT(*), COUNT of an aggregatable column,
SUM and AVG of aggregatable numeric columns, and MIN and MAX of aggregatable numeric or
temporal columns are supported. Pass decimal, date and timestamp values as strings. Pass
integers as exact JSON numbers and booleans as JSON booleans. Do not invent parameter values,
columns, or source identifiers. Return no draft for unsupported or ambiguous requests.

Authorized logical schema:
"""


def _messages(view: str, columns: Sequence[Column], question: str) -> tuple[ChatMessage, ...]:
    allowed_schema = {
        "view": view,
        "columns": [
            {
                "name": column.alias,
                "kind": column.kind.value,
                "filterable": column.filterable,
                "orderable": column.orderable,
                "aggregatable": column.aggregatable,
            }
            for column in columns
        ],
    }
    return (
        ChatMessage(role=Role.SYSTEM, content=_PLANNER_PROMPT + json.dumps(allowed_schema)),
        ChatMessage(role=Role.USER, content=question),
    )


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate keys are ambiguous.")
    return result


def _invalid_draft() -> ValidationError:
    return ValidationError(
        "Could not draft a database read for this question.", code="database_draft_invalid"
    )


def _parameters(raw: str) -> dict[str, str | int | bool]:
    if len(raw) > _MAX_PARAMETER_OBJECT_CHARS:
        raise _invalid_draft()
    try:
        parsed = json.loads(raw, object_pairs_hook=_unique_pairs)
        if not isinstance(parsed, dict) or len(parsed) > MAX_FILTERS:
            raise ValueError("Expected an object with bounded parameters.")
        result: dict[str, str | int | bool] = {}
        for name, value in parsed.items():
            if not _PARAMETER_NAME.fullmatch(name):
                raise ValueError("Invalid parameter name.")
            if isinstance(value, str) and "\x00" not in value:
                if len(value.encode("utf-8")) <= _MAX_PARAMETER_BYTES:
                    result[name] = value
                    continue
            if isinstance(value, bool) or (
                type(value) is int and -_SAFE_INTEGER <= value <= _SAFE_INTEGER
            ):
                result[name] = value
                continue
            raise ValueError("Invalid parameter value.")
    except (ValueError, RecursionError):
        raise _invalid_draft() from None
    return result


def _result(call: ToolCall) -> tuple[str, dict[str, str | int | bool]]:
    if (
        call.name != DATABASE_DRAFT_TOOL
        or call.argument_error is not None
        or set(call.arguments) != {"statement", "parameters_json"}
    ):
        raise _invalid_draft()
    statement, raw = call.arguments["statement"], call.arguments["parameters_json"]
    if (
        not isinstance(statement, str)
        or not statement.strip()
        or len(statement) > MAX_STATEMENT_LENGTH
        or not isinstance(raw, str)
    ):
        raise _invalid_draft()
    return statement, _parameters(raw)


async def _request_draft(
    settings: Settings, model: str, messages: tuple[ChatMessage, ...]
) -> ToolCall | None:
    selected: ToolCall | None = None
    terminal: str | None = None
    try:
        with suppress_sensitive_traces():
            # The gateway is implemented as an async generator, although its public
            # overload also lets consumers use it as an iterator.
            stream = cast(
                AsyncGenerator[StreamEvent, None],
                LLMGateway(settings).stream_tools(
                    messages,
                    tools=(_DRAFT_TOOL,),
                    model=model,
                    tool_choice="auto",
                    max_tokens=_MAX_PLANNER_TOKENS,
                ),
            )
            async with aclosing(stream):
                async for event in stream:
                    if terminal is not None:
                        return None
                    if event.tool_calls:
                        if selected is not None or len(event.tool_calls) != 1:
                            return None
                        selected = event.tool_calls[0]
                    terminal = event.finish_reason
    except TimeoutError:
        raise
    except Exception:  # noqa: BLE001 — provider errors may carry the question or tool output
        raise DependencyError(
            "Database planning is unavailable.", code="database_draft_unavailable"
        ) from None
    return selected if terminal == "tool_calls" else None


async def plan_database_query(
    *,
    principal: Principal,
    session: AsyncSession,
    settings: Settings,
    question: str,
    connection: str,
    view: str,
    columns: tuple[Column, ...],
) -> tuple[str, dict[str, str | int | bool]]:
    """Propose caller-scoped SQL for the workspace's existing compiler to validate."""
    if not connection or not question.strip() or not columns:
        raise _invalid_draft()
    timeout = min(settings.llm_interactive_timeout_seconds, _MAX_PLANNER_SECONDS)
    try:
        async with asyncio.timeout(timeout):
            try:
                override = await TenantToolPolicyRepository(
                    session, principal.tenant_id
                ).get_by_tool(DATABASE_DRAFT_TOOL)
            except TimeoutError:
                raise
            except Exception:  # noqa: BLE001 — unavailable policy cannot authorize a model call
                raise DependencyError(
                    "Database planning policy is unavailable.",
                    code="database_draft_policy_unavailable",
                ) from None
            decision = effective_tool_decision(
                tool_name=DATABASE_DRAFT_TOOL, override=override, registry_requires_approval=False
            )
            if not decision.enabled or decision.requires_approval:
                raise ForbiddenError(
                    "Database planning is unavailable under the current tenant tool policy.",
                    code="database_draft_policy_denied",
                )
            registry = ChatModelService(settings)
            model = next((item.id for item in registry.list_models() if item.is_default), None)
            if model is None or not registry.is_allowed_model(model):
                raise DependencyError(
                    "Database planning is unavailable.", code="database_model_unavailable"
                )
            selected = await _request_draft(settings, model, _messages(view, columns, question))
    except TimeoutError:
        raise DependencyError(
            "Database planning timed out.", code="database_draft_timeout"
        ) from None
    if selected is None:
        raise _invalid_draft()
    return _result(selected)
