"""Value types and a parser for the deliberately small direct query grammar."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

MAX_STATEMENT_LENGTH = 2048
MAX_FIELDS = 16
MAX_FILTERS = 8
MAX_OFFSET = 10_000

_IDENTIFIER = re.compile(r"[a-z_][a-z_0-9]{0,62}", re.ASCII | re.I)
_TOKEN = re.compile(
    r"\s+|:[a-z_][a-z_0-9]{0,39}|[a-z_][a-z_0-9]{0,62}|<=|>=|!=|[=<>(),*;]",
    re.ASCII | re.I,
)
_KEYWORDS = frozenset(
    "select from where as and or is null not group by order asc desc "
    "join limit offset into distinct union for".split()
)


class QueryRejected(ValueError):
    """Static, safe validation detail. Never include a token or parameter value."""

    def __init__(self, reason: str = "invalid_query") -> None:
        super().__init__("Direct query was rejected.")
        self.reason = reason


class ColumnType(StrEnum):
    TEXT = "text"
    INTEGER = "integer"
    DECIMAL = "decimal"
    BOOLEAN = "boolean"
    DATE = "date"
    TIMESTAMP = "timestamp"


class Aggregate(StrEnum):
    COUNT = "count"
    SUM = "sum"
    AVG = "avg"
    MIN = "min"
    MAX = "max"


@dataclass(frozen=True, slots=True)
class Column:
    alias: str
    physical: str
    kind: ColumnType
    filterable: bool = False
    orderable: bool = False
    aggregatable: bool = False
    unit: str | None = None
    precision: int | None = None
    selectable: bool = True
    groupable: bool | None = None


@dataclass(frozen=True, slots=True)
class View:
    alias: str
    schema: str
    relation: str
    tenant_column: str
    principal_column: str
    page_key: str
    columns: tuple[Column, ...]


@dataclass(frozen=True, slots=True)
class Projection:
    column: str | None
    aggregate: Aggregate | None = None
    alias: str | None = None


@dataclass(frozen=True, slots=True)
class Predicate:
    column: str
    operator: str
    parameter: str | None = None


@dataclass(frozen=True, slots=True)
class Ordering:
    column: str
    descending: bool


@dataclass(frozen=True, slots=True)
class SelectQuery:
    projections: tuple[Projection, ...]
    view: str
    predicates: tuple[Predicate, ...]
    groups: tuple[str, ...]
    orders: tuple[Ordering, ...]


class _Parser:
    def __init__(self, sql: str) -> None:
        if not sql or len(sql) > MAX_STATEMENT_LENGTH:
            raise QueryRejected()
        self._tokens: list[str] = []
        end = 0
        for match in _TOKEN.finditer(sql):
            if match.start() != end:
                raise QueryRejected()
            token = match.group()
            if not token.isspace():
                self._tokens.append(token.lower())
            end = match.end()
        if end != len(sql):
            raise QueryRejected()
        self._position = 0

    def _peek(self) -> str:
        return self._tokens[self._position] if self._position < len(self._tokens) else ""

    def _pop(self) -> str:
        token = self._peek()
        if not token:
            raise QueryRejected()
        self._position += 1
        return token

    def _take(self, expected: str) -> bool:
        if self._peek() != expected:
            return False
        self._position += 1
        return True

    def _require(self, expected: str) -> None:
        if not self._take(expected):
            raise QueryRejected()

    def _identifier(self) -> str:
        token = self._pop()
        if _IDENTIFIER.fullmatch(token) is None or token in _KEYWORDS:
            raise QueryRejected()
        return token

    def _projection(self) -> Projection:
        column = self._identifier()
        if self._take("("):
            try:
                aggregate = Aggregate(column)
            except ValueError:
                raise QueryRejected() from None
            if self._take("*"):
                if aggregate is not Aggregate.COUNT:
                    raise QueryRejected()
                source = None
            else:
                source = self._identifier()
            self._require(")")
        else:
            source, aggregate = column, None
        alias = self._identifier() if self._take("as") else None
        return Projection(source, aggregate, alias)

    def _predicate(self) -> Predicate:
        column = self._identifier()
        operator = self._pop()
        if operator == "is":
            operator = "is not null" if self._take("not") else "is null"
            self._require("null")
            return Predicate(column, operator)
        if operator not in {"=", "!=", "<", "<=", ">", ">="}:
            raise QueryRejected()
        parameter = self._pop()
        if not parameter.startswith(":"):
            raise QueryRejected()
        return Predicate(column, operator, parameter[1:])

    def _ordering(self) -> Ordering:
        column = self._identifier()
        descending = self._take("desc")
        if not descending:
            self._take("asc")
        return Ordering(column, descending)

    def _sequence[T](self, item: Callable[[], T], separator: str, maximum: int) -> tuple[T, ...]:
        result = [item()]
        while self._take(separator):
            if len(result) >= maximum:
                raise QueryRejected()
            result.append(item())
        return tuple(result)

    def parse(self) -> SelectQuery:
        self._require("select")
        projections: tuple[Projection, ...] = self._sequence(self._projection, ",", MAX_FIELDS)
        self._require("from")
        view = self._identifier()
        predicates: tuple[Predicate, ...] = ()
        groups: tuple[str, ...] = ()
        ordering: tuple[Ordering, ...] = ()
        if self._take("where"):
            predicates = self._sequence(self._predicate, "and", MAX_FILTERS)
        if self._take("group"):
            self._require("by")
            groups = self._sequence(self._identifier, ",", MAX_FILTERS)
        if self._take("order"):
            self._require("by")
            ordering = self._sequence(self._ordering, ",", MAX_FILTERS)
        self._take(";")
        if self._peek():
            raise QueryRejected()
        return SelectQuery(projections, view, predicates, groups, ordering)


def parse_query(sql: str) -> SelectQuery:
    return _Parser(sql).parse()
