"""Freeze database mode before cross-tier work (#1039)."""

from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker


@pytest.fixture(scope="module")
def spec():
    return yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "contracts/openapi.yaml").read_text(encoding="utf-8")
    )


@pytest.mark.parametrize(
    ("operation", "verb", "response"),
    [
        ("catalog", "get", "DatabaseCatalog"),
        ("plan", "post", "DatabaseDraft"),
        ("query", "post", "DatabasePage"),
    ],
)
def test_database_reads_are_authenticated_and_uncacheable(spec, operation, verb, response):
    path = spec["paths"][f"/database/{operation}"]
    assert set(path) == {verb}
    op = path[verb]
    assert op.get("security", spec["security"]) == [{"bearerAuth": []}]
    assert not op.get("parameters")
    ok = op["responses"]["200"]
    assert ok["headers"]["Cache-Control"]["schema"]["const"] == "private, no-store"
    assert ok["content"]["application/json"]["schema"]["$ref"].endswith("/" + response)
    assert {"401", "503"} <= op["responses"].keys()
    for status, item in op["responses"].items():
        if status != "200":
            problem = spec["components"]["responses"][item["$ref"].split("/")[-1]]
            assert problem["headers"]["Cache-Control"]["schema"]["const"] == "private, no-store"
            assert "application/problem+json" in problem["content"]
    if verb == "post":
        assert {"404", "422"} <= op["responses"].keys()
        assert op["requestBody"]["required"]


def test_database_query_accepts_only_bounded_logical_scope(spec):
    def validator(name):
        return Draft202012Validator(
            {"components": spec["components"], "$ref": f"#/components/schemas/{name}"},
            format_checker=FormatChecker(),
        )

    fields = {"connection": "sales", "view": "orders"}
    query = {**fields, "statement": "SELECT amount FROM orders", "parameters": {}}
    validate = validator("DatabaseQuery")
    validate.validate(query)
    for change in (
        {"host": "localhost"},
        {"user_id": "me"},
        {"connection": "sales.private"},
        {"statement": "x" * 2049},
        {"limit": 101},
        {"parameters": {"x": [1]}},
        {"parameters": {"Start": 1}},
        {"parameters": {"id": 9007199254740992}},
        {"cursor": "a" * 513},
    ):
        assert not validate.is_valid({**query, **change})
    ask = validator("DatabaseQuestion")
    ask.validate({**fields, "question": "What were the totals?"})
    assert not ask.is_valid({**fields, "question": "Count", "messages": []})
    cell = validator("DatabaseCell")
    for value in (None, "9007199254740993", "0.0000001", True):
        cell.validate(value)
    for value in (9007199254740993, 0.1, {"value": 1}, ["raw"]):
        assert not cell.is_valid(value)
