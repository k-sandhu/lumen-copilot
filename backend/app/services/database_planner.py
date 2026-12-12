"""Deterministic SQL drafts for the dedicated database workspace."""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from typing import TYPE_CHECKING

from app.core.errors import DependencyError, ForbiddenError, ValidationError
from app.db.repositories import TenantToolPolicyRepository
from app.domain.direct_query import MAX_FIELDS, Column, ColumnType, QueryRejected, parse_query
from app.services.tool_policy_service import DATABASE_DRAFT_TOOL, effective_tool_decision

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.auth.principal import Principal
    from app.core.config import Settings

_MAX_QUESTION_CHARS = 2000
_MAX_POLICY_SECONDS = 10.0
_LOGICAL_NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
_LIST_SEPARATOR = re.compile(r",\s*(?:and )?| and ")
_AGGREGATES = {"total": "SUM", "average": "AVG"}


def _invalid_draft() -> ValidationError:
    return ValidationError(
        'Try "how many rows?", "show column", "total column", or "average column". '
        "Use the SQL editor for filters and other conditions.",
        code="database_draft_invalid",
    )


def _resolve_name(lookup: dict[str, set[Column]], name: str) -> Column:
    candidates = lookup.get(name, set())
    if len(candidates) != 1:
        raise _invalid_draft()
    return next(iter(candidates))


def _show_columns(lookup: dict[str, set[Column]], expression: str) -> str:
    names = [name.strip() for name in _LIST_SEPARATOR.split(expression)]
    if len(names) > MAX_FIELDS:
        raise _invalid_draft()
    if len(names) > 1 and expression in lookup:
        # A title such as "Profit and Loss" may also name two authorized fields.
        if all(name in lookup for name in names):
            raise _invalid_draft()
        names = [expression]
    aliases = [_resolve_name(lookup, name).alias for name in names]
    if len(set(aliases)) != len(aliases):
        raise _invalid_draft()
    return ", ".join(aliases)


def _draft_statement(question: str, view: str, columns: tuple[Column, ...]) -> str:
    if (
        not question.isascii()
        or len(question) > _MAX_QUESTION_CHARS
        or not columns
        or not _LOGICAL_NAME.fullmatch(view)
        or any(not _LOGICAL_NAME.fullmatch(column.alias) for column in columns)
    ):
        raise _invalid_draft()
    normalized = " ".join(question.lower().split()).removesuffix("?").rstrip()
    if normalized == "how many rows":
        projection = "COUNT(*) AS row_count"
    else:
        command, _, expression = normalized.partition(" ")
        lookup: dict[str, set[Column]] = defaultdict(set)
        for column in columns:
            lookup[column.alias].add(column)
            lookup[" ".join(column.alias.replace("_", " ").split())].add(column)
        if command == "show":
            projection = _show_columns(lookup, expression)
        elif command in _AGGREGATES:
            column = _resolve_name(lookup, expression)
            if not column.aggregatable or column.kind not in (
                ColumnType.INTEGER,
                ColumnType.DECIMAL,
            ):
                raise _invalid_draft()
            projection = f"{_AGGREGATES[command]}({column.alias}) AS {command}_{column.alias}"
        else:
            raise _invalid_draft()
    statement = f"SELECT {projection} FROM {view}"
    try:
        parsed = parse_query(statement)
    except QueryRejected:
        raise _invalid_draft() from None
    if parsed.view != view:
        raise _invalid_draft()
    return statement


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
    """Propose an authorized logical SELECT without calling a model or database source."""
    if not connection:
        raise _invalid_draft()
    try:
        async with asyncio.timeout(
            min(settings.llm_interactive_timeout_seconds, _MAX_POLICY_SECONDS)
        ):
            override = await TenantToolPolicyRepository(session, principal.tenant_id).get_by_tool(
                DATABASE_DRAFT_TOOL
            )
    except TimeoutError:
        raise DependencyError(
            "Database planning timed out.", code="database_draft_timeout"
        ) from None
    except Exception:  # noqa: BLE001 — unavailable policy cannot authorize a draft
        raise DependencyError(
            "Database planning policy is unavailable.", code="database_draft_policy_unavailable"
        ) from None
    decision = effective_tool_decision(
        tool_name=DATABASE_DRAFT_TOOL, override=override, registry_requires_approval=False
    )
    if not decision.enabled or decision.requires_approval:
        raise ForbiddenError(
            "Database planning is unavailable under the current tenant tool policy.",
            code="database_draft_policy_denied",
        )
    return _draft_statement(question, view, columns), {}
