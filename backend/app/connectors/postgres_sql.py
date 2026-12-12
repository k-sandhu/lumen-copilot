"""Render authorized direct-query nodes into a parameterized PostgreSQL SELECT."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from app.domain.direct_query import (
    MAX_OFFSET,
    Aggregate,
    Column,
    ColumnType,
    Projection,
    QueryRejected,
    SelectQuery,
    View,
)

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,62}")
_DECIMAL = re.compile(r"-?[0-9]{1,32}(?:\.[0-9]{1,18})?")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_OPERATORS = {"=": "=", "!=": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}
_NULL_OPERATORS = {"is null": "IS NULL", "is not null": "IS NOT NULL"}
_NUMERIC = frozenset({ColumnType.INTEGER, ColumnType.DECIMAL})
_ORDERED_AGGREGATE = _NUMERIC | {ColumnType.DATE, ColumnType.TIMESTAMP}
_CELL_BYTES = 16_384
WIDE_FLAG = "_direct_wide"

BoundValue = str | int | bool | Decimal | date | datetime


@dataclass(frozen=True, slots=True)
class ResultColumn:
    name: str
    kind: ColumnType
    unit: str | None = None
    precision: int | None = None


@dataclass(frozen=True, slots=True)
class CompiledQuery:
    sql: str
    values: tuple[BoundValue, ...]
    columns: tuple[ResultColumn, ...]


def identifier(name: str) -> str:
    if _IDENTIFIER.fullmatch(name) is None:
        raise QueryRejected("invalid_view_policy")
    return f'"{name}"'


def _typed_value(kind: ColumnType, value: object) -> BoundValue:
    try:
        if kind is ColumnType.TEXT and isinstance(value, str):
            if "\x00" not in value and len(value.encode()) <= 4096:
                return value
        elif kind is ColumnType.INTEGER and type(value) is int and -(2**63) <= value < 2**63:
            return value
        elif kind is ColumnType.BOOLEAN and isinstance(value, bool):
            return value
        elif kind is ColumnType.DECIMAL and isinstance(value, str) and _DECIMAL.fullmatch(value):
            return Decimal(value)
        elif kind is ColumnType.DATE and isinstance(value, str) and _DATE.fullmatch(value):
            return date.fromisoformat(value)
        elif kind is ColumnType.TIMESTAMP and isinstance(value, str) and len(value) <= 48:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None and "T" in value:
                return parsed.astimezone(UTC)
    except (ValueError, InvalidOperation, OverflowError):
        pass
    raise QueryRejected("invalid_parameter")


def _column(allowed: Mapping[str, Column], alias: str) -> Column:
    if (column := allowed.get(alias)) is None:
        raise QueryRejected("column_scope")
    return column


def _project(
    projection: Projection, allowed: Mapping[str, Column]
) -> tuple[str, ResultColumn, str | None]:
    column = _column(allowed, projection.column) if projection.column is not None else None
    if column is not None and not column.selectable:
        raise QueryRejected("column_scope")
    aggregate = projection.aggregate
    if aggregate is None:
        if column is None:
            raise QueryRejected()
        field = identifier(column.physical)
        output = ResultColumn(
            projection.alias or column.alias, column.kind, column.unit, column.precision
        )
        if column.kind is not ColumnType.TEXT:
            return field, output, None
        oversized = f"pg_catalog.octet_length({field}) > {_CELL_BYTES}"
        return f"CASE WHEN {oversized} THEN NULL ELSE {field} END", output, oversized

    if not isinstance(aggregate, Aggregate):
        raise QueryRejected()
    if column is None:
        if aggregate is not Aggregate.COUNT:
            raise QueryRejected()
        return (
            "pg_catalog.count(*)",
            ResultColumn(projection.alias or "count", ColumnType.INTEGER),
            None,
        )
    if not column.aggregatable:
        raise QueryRejected("column_scope")

    if aggregate is Aggregate.COUNT:
        kind, unit, precision = ColumnType.INTEGER, None, None
    elif aggregate in {Aggregate.AVG, Aggregate.SUM}:
        if column.kind not in _NUMERIC:
            raise QueryRejected("aggregate_type")
        kind, unit, precision = ColumnType.DECIMAL, column.unit, column.precision
    else:
        if column.kind not in _ORDERED_AGGREGATE:
            raise QueryRejected("aggregate_type")
        kind, unit, precision = column.kind, column.unit, column.precision
    field = identifier(column.physical)
    if column.kind is ColumnType.INTEGER and aggregate in {Aggregate.AVG, Aggregate.SUM}:
        field += "::numeric"
    return (
        f"pg_catalog.{aggregate.value}({field})",
        ResultColumn(
            projection.alias or f"{aggregate.value}_{column.alias}", kind, unit, precision
        ),
        None,
    )


def _filters(
    query: SelectQuery,
    allowed: Mapping[str, Column],
    parameters: Mapping[str, object],
    values: list[BoundValue],
) -> list[str]:
    filters = []
    used: set[str] = set()
    for predicate in query.predicates:
        column = _column(allowed, predicate.column)
        if not column.filterable:
            raise QueryRejected("column_scope")
        field = identifier(column.physical)
        if predicate.operator in _NULL_OPERATORS and predicate.parameter is None:
            filters.append(f"{field} {_NULL_OPERATORS[predicate.operator]}")
        elif predicate.operator in _OPERATORS and predicate.parameter in parameters:
            assert predicate.parameter is not None
            used.add(predicate.parameter)
            values.append(_typed_value(column.kind, parameters[predicate.parameter]))
            filters.append(f"{field} {_OPERATORS[predicate.operator]} ${len(values)}")
        else:
            raise QueryRejected("invalid_parameter")
    if used != set(parameters):
        raise QueryRejected("invalid_parameter")
    return filters


def _group_and_order(
    query: SelectQuery, view: View, allowed: Mapping[str, Column]
) -> tuple[list[str], list[str]]:
    grouping = set(query.groups)
    aggregate = any(projection.aggregate is not None for projection in query.projections)
    if grouping or aggregate:
        if any(p.aggregate is None and p.column not in grouping for p in query.projections):
            raise QueryRejected("invalid_grouping")
        if any(order.column not in grouping for order in query.orders):
            raise QueryRejected("invalid_grouping")
    grouped_columns = [_column(allowed, alias) for alias in query.groups]
    if any(
        not (column.orderable if column.groupable is None else column.groupable)
        for column in grouped_columns
    ):
        raise QueryRejected("column_scope")
    grouped_fields = [column.physical for column in grouped_columns]
    groups = [f'"source".{identifier(field)}' for field in grouped_fields]
    orders = []
    ordered_fields: set[str] = set()
    for order in query.orders:
        column = _column(allowed, order.column)
        if not column.orderable or column.physical in ordered_fields:
            raise QueryRejected("column_scope")
        ordered_fields.add(column.physical)
        direction = "DESC" if order.descending else "ASC"
        orders.append(f'"source".{identifier(column.physical)} {direction} NULLS LAST')
    if grouping:
        orders.extend(
            f'"source".{identifier(field)} ASC NULLS LAST'
            for field in grouped_fields
            if field not in ordered_fields
        )
    elif not aggregate and view.page_key not in ordered_fields:
        orders.append(f'"source".{identifier(view.page_key)} ASC NULLS LAST')
    return groups, orders


def compile_query(
    query: SelectQuery,
    view: View,
    *,
    allowed_columns: frozenset[str],
    parameters: Mapping[str, object],
    tenant_value: str,
    principal_value: str,
    limit: int,
    offset: int,
) -> CompiledQuery:
    if (
        query.view != view.alias
        or type(limit) is not int
        or type(offset) is not int
        or not 1 <= limit <= 101
        or not 0 <= offset <= MAX_OFFSET
        or not allowed_columns
        or not isinstance(tenant_value, str)
        or not isinstance(principal_value, str)
        or not tenant_value
        or not principal_value
    ):
        raise QueryRejected("invalid_query_scope")

    allowed = {column.alias: column for column in view.columns if column.alias in allowed_columns}
    projections = [_project(projection, allowed) for projection in query.projections]
    columns = tuple(output for _, output, _ in projections)
    names = {column.name for column in columns}
    if not columns or len(names) != len(columns) or WIDE_FLAG in names:
        raise QueryRejected("invalid_projection")

    rendered = [f"{sql} AS {identifier(output.name)}" for sql, output, _ in projections]
    too_wide = [f"({sql})" for _, _, sql in projections if sql is not None]
    if too_wide:
        rendered.append(f"({' OR '.join(too_wide)}) AS {identifier(WIDE_FLAG)}")

    values: list[BoundValue] = [tenant_value, principal_value]
    predicates = [
        f'{identifier(view.tenant_column)} COLLATE "C" = $1',
        f'{identifier(view.principal_column)} COLLATE "C" = $2',
        *_filters(query, allowed, parameters, values),
    ]
    groups, orders = _group_and_order(query, view, allowed)
    parts = [
        "SELECT " + ", ".join(rendered),
        f'FROM {identifier(view.schema)}.{identifier(view.relation)} AS "source"',
        "WHERE " + " AND ".join(predicates),
    ]
    if groups:
        parts.append("GROUP BY " + ", ".join(groups))
    if orders:
        parts.append("ORDER BY " + ", ".join(orders))
    values.extend([limit, offset])
    parts.append(f"LIMIT ${len(values) - 1} OFFSET ${len(values)}")
    return CompiledQuery(" ".join(parts), tuple(values), columns)
