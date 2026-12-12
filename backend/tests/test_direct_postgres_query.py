"""The bounded SQL grammar and renderer never forward caller-SQL text."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from app.connectors.postgres_sql import compile_query
from app.domain.direct_query import (
    Column,
    ColumnType,
    QueryRejected,
    View,
    parse_query,
)


def _view() -> View:
    return View(
        alias="sales",
        schema="reporting",
        relation="governed_sales",
        tenant_column="tenant_key",
        principal_column="owner_key",
        page_key="row_key",
        columns=(
            Column("region", "sales_region", ColumnType.TEXT, filterable=True, orderable=True),
            Column(
                "amount",
                "cost",
                ColumnType.DECIMAL,
                filterable=True,
                orderable=True,
                aggregatable=True,
                unit="CAD",
                precision=4,
            ),
            Column("sale_date", "day", ColumnType.DATE, filterable=True, orderable=True),
            Column("hidden", "private_note", ColumnType.TEXT, filterable=True, orderable=True),
        ),
    )


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT region FROM sales; SELECT hidden FROM sales",
        "SELECT * FROM sales",
        "SELECT pg_sleep(:seconds) FROM sales",
        "SELECT region FROM reporting.sales",
        "SELECT region FROM sales -- facet request",
        "SELECT region FROM sales WHERE region = 'inline value'",
        "SELECT DISTINCT region FROM sales",
        "SELECT region FROM sales INTO results",
        "SELECT region FROM sales FOR UPDATE",
        "SELECT region FROM sales UNION SELECT region FROM sales",
        "SELECT region FROM sales WHERE region = :region OR amount > :amount",
        "SELECT region FROM sales LIMIT 100000",
        "COPY sales TO STDOUT",
        "WITH named AS (SELECT region FROM sales) SELECT region FROM named",
    ],
)
def test_ambiguous_and_out_of_scope_statement_shapes_fail_closed(statement: str) -> None:
    with pytest.raises(QueryRejected):
        parse_query(statement)


def test_compilation_projects_preapproved_names_and_binds_every_value() -> None:
    query = parse_query(
        "SELECT region, amount FROM sales WHERE sale_date >= :start "
        "AND region = :word ORDER BY amount DESC;"
    )
    compiled = compile_query(
        query,
        _view(),
        allowed_columns=frozenset({"region", "amount", "sale_date"}),
        parameters={"start": "2025-01-01", "word": "fixture string with punctuation '"},
        tenant_value="tenant-a",
        principal_value="subject-key",
        limit=4,
        offset=5,
    )
    assert compiled.values == (
        "tenant-a",
        "subject-key",
        date(2025, 1, 1),
        "fixture string with punctuation '",
        4,
        5,
    )
    assert 'FROM "reporting"."governed_sales"' in compiled.sql
    assert '"tenant_key" COLLATE "C" = $1' in compiled.sql
    assert '"owner_key" COLLATE "C" = $2' in compiled.sql
    assert '"day" >= $3' in compiled.sql
    assert '"sales_region" = $4' in compiled.sql
    assert (
        'ORDER BY "source"."cost" DESC NULLS LAST, "source"."row_key" ASC NULLS LAST'
        in compiled.sql
    )
    assert "LIMIT $5 OFFSET $6" in compiled.sql
    assert "fixture string" not in compiled.sql
    assert [column.name for column in compiled.columns] == ["region", "amount"]
    assert compiled.columns[1].unit == "CAD"
    assert compiled.columns[1].precision == 4


@pytest.mark.parametrize(
    ("statement", "params"),
    [
        ("SELECT hidden FROM sales", {}),
        ("SELECT region FROM sales WHERE hidden = :x", {"x": "fixture"}),
        ("SELECT region FROM sales ORDER BY hidden", {}),
        ("SELECT SUM(hidden) AS total FROM sales", {}),
        ("SELECT amount FROM sales WHERE amount = :x", {"x": "NaN"}),
        ("SELECT amount FROM sales WHERE amount = :x", {"x": 1.1}),
        ("SELECT amount FROM sales WHERE sale_date = :x", {"x": "2025-02-30"}),
        ("SELECT amount FROM sales WHERE amount = :x", {"unexpected": "12.0000"}),
        ("SELECT amount FROM sales", {"unexpected": "12.0000"}),
        ("SELECT region, SUM(amount) FROM sales", {}),
        ("SELECT region AS same, amount AS same FROM sales", {}),
    ],
)
def test_policy_rejects_hidden_columns_and_bad_parameter_shapes(
    statement: str, params: dict
) -> None:
    with pytest.raises(QueryRejected):
        compile_query(
            parse_query(statement),
            _view(),
            allowed_columns=frozenset({"region", "amount", "sale_date"}),
            parameters=params,
            tenant_value="tenant-a",
            principal_value="subject-key",
            limit=4,
            offset=0,
        )


def test_grouped_query_preserves_decimal_precision_and_units() -> None:
    compiled = compile_query(
        parse_query(
            "SELECT region, SUM(amount) AS total FROM sales WHERE amount > :minimum "
            "GROUP BY region"
        ),
        _view(),
        allowed_columns=frozenset({"region", "amount"}),
        parameters={"minimum": "12.3400"},
        tenant_value="tenant-a",
        principal_value="subject-key",
        limit=4,
        offset=0,
    )
    assert compiled.values[2] == Decimal("12.3400")
    assert compiled.values[2].as_tuple().exponent == -4
    assert 'pg_catalog.sum("cost") AS "total"' in compiled.sql
    assert 'GROUP BY "source"."sales_region"' in compiled.sql
    assert 'ORDER BY "source"."sales_region" ASC NULLS LAST' in compiled.sql
    assert compiled.columns[1].kind is ColumnType.DECIMAL
    assert compiled.columns[1].unit == "CAD"


def test_caller_alias_cannot_override_the_approved_sort_key() -> None:
    compiled = compile_query(
        parse_query("SELECT region AS row_key FROM sales"),
        _view(),
        allowed_columns=frozenset({"region"}),
        parameters={},
        tenant_value="tenant-a",
        principal_value="subject-key",
        limit=4,
        offset=0,
    )
    assert 'AS "row_key"' in compiled.sql
    assert 'ORDER BY "source"."row_key" ASC NULLS LAST' in compiled.sql


def test_grouping_cannot_sort_a_column_outside_the_declared_order_policy() -> None:
    view = _view()
    restricted = replace(
        view, columns=(replace(view.columns[0], orderable=False), *view.columns[1:])
    )
    with pytest.raises(QueryRejected, match="Direct query was rejected") as denied:
        compile_query(
            parse_query("SELECT region, COUNT(*) FROM sales GROUP BY region"),
            restricted,
            allowed_columns=frozenset({"region"}),
            parameters={},
            tenant_value="tenant-a",
            principal_value="subject-key",
            limit=4,
            offset=0,
        )
    assert denied.value.reason == "column_scope"
