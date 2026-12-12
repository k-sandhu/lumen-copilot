"""Freeze the additive Home handoff before implementing either tier (#987)."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[2] / "contracts" / "openapi.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_home_request_is_bounded_authenticated_and_read_only(spec: dict[str, Any]) -> None:
    path = spec["paths"]["/home/documents"]
    assert set(path) == {"get"}
    op = path["get"]
    assert op["operationId"] == "listHomeDocuments"
    assert op.get("security", spec["security"]) == [{"bearerAuth": []}]
    assert "requestBody" not in op
    params = {
        p["name"]: p
        for p in (
            spec["components"]["parameters"][v["$ref"].split("/")[-1]] if "$ref" in v else v
            for v in op["parameters"]
        )
    }
    assert set(params) == {"feed", "cursor", "limit"}
    assert all(p["in"] == "query" for p in params.values())
    assert params["feed"]["required"]
    cursor = params["cursor"]["schema"]
    assert cursor == {"type": "string", "minLength": 1, "maxLength": 512}
    assert set(params["feed"]["schema"]["enum"]) == {"uploads", "additions"}
    bound = params["limit"]["schema"]
    assert bound["default"] == 8
    assert bound["type"] == "integer"
    assert (bound["minimum"], bound["maximum"]) == (1, 20)
    responses = op["responses"]
    for code, problem in (("401", "Unauthorized"), ("422", "ValidationError")):
        assert responses[code]["$ref"] == f"#/components/responses/{problem}"
    ok = responses["200"]
    assert ok["headers"]["Cache-Control"]["required"] is True
    assert ok["headers"]["Cache-Control"]["schema"]["const"] == "private, no-store"
    assert ok["content"]["application/json"]["schema"]["$ref"] == (
        "#/components/schemas/HomeDocumentPage"
    )


def test_only_known_layouts_can_be_saved_and_reset(spec: dict[str, Any]) -> None:
    schemas = spec["components"]["schemas"]
    update = Draft202012Validator(schemas["UserPreferencesUpdate"])
    read = Draft202012Validator(schemas["UserPreferences"])
    fresh = {"default_model_id": None, "custom_instructions": None, "updated_at": None}
    read.validate(fresh)  # Compatible with servers predating Home.
    for layout in ("ask_resume", "start_task", "team_workspace"):
        update.validate({"home_layout": layout})
        read.validate({**fresh, "home_layout": layout})
    update.validate({"home_layout": None})
    update.validate({"default_model_id": None})
    assert not read.is_valid({**fresh, "home_layout": None})
    assert not update.is_valid({"home_layout": "other"})
    assert not update.is_valid({"home_layout": "ask_resume", "user_id": "another"})
    assert not update.is_valid({})


def test_home_response_cannot_disclose_extra_metadata(spec: dict[str, Any]) -> None:
    schemas = spec["components"]["schemas"]
    validator = Draft202012Validator(
        {"components": spec["components"], **schemas["HomeDocumentPage"]},
        format_checker=FormatChecker(),
    )
    doc = {
        "id": "b23cb62b-a142-47a0-b8a9-80da778b4321",
        "filename": "Brief.pdf",
        "created_at": "2026-12-11T12:00:00Z",
    }
    page = {"items": [doc], "next_cursor": None}
    validator.validate(page)
    validator.validate({"items": [], "next_cursor": None})
    validator.validate({**page, "next_cursor": "opaque"})
    for bad in (
        {"items": []},
        {**page, "total": 42},
        {**page, "next_cursor": ""},
        {**page, "items": [doc] * 21},
        {**page, "items": [{**doc, "owner_id": "private"}]},
        {**page, "items": [{**doc, "id": "invalid"}]},
        {**page, "items": [{"id": doc["id"]}]},
    ):
        assert not validator.is_valid(bad)
