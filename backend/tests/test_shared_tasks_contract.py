"""Privacy and concurrency guarantees of the task list handoff (#1000)."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker

LIST = "/task-lists/{listId}"
TASKS = LIST + "/tasks"
ID = "1592e9c2-e139-49ad-995b-fb40075d2578"


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[2] / "contracts" / "openapi.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_private_task_operations(spec: dict[str, Any]) -> None:
    for path, verbs in {
        "/task-lists": {"get", "post"},
        LIST: {"get"},
        LIST + "/members": {"post"},
        LIST + "/members/{memberId}": {"delete"},
        TASKS: {"get", "post"},
        TASKS + "/{taskId}": {"get", "patch"},
    }.items():
        item = spec["paths"][path]
        assert set(item) - {"parameters"} == verbs
        for verb in verbs:
            op = item[verb]
            assert op.get("security", spec["security"]) == [{"bearerAuth": []}]
            responses = op["responses"]
            required = {"401", "422"}
            if path != "/task-lists":
                required.add("404")
                if verb != "get":
                    required.add("403")
                if verb == "patch" or "/members" in path:
                    required.add("409")
            assert required <= responses.keys()
            assert all(responses[k]["$ref"].startswith("#/components/responses/") for k in required)
            ok = responses["201" if verb == "post" and "/members" not in path else "200"]
            assert ok["headers"]["Cache-Control"]["schema"]["const"] == "private, no-store"
    for path in ("/task-lists", TASKS):
        params = spec["paths"][path]["get"]["parameters"]
        assert {"$ref": "#/components/parameters/Limit"} in params
        assert any(p.get("schema", {}).get("maxLength") == 512 for p in params)
    remove = spec["paths"][LIST + "/members/{memberId}"]["delete"]
    assert any(p["name"] == "version" and p["required"] for p in remove["parameters"])


def test_reject_blind_updates_and_privilege_fields(spec: dict[str, Any]) -> None:
    def validator(name: str) -> Draft202012Validator:
        return Draft202012Validator(
            {"components": spec["components"], **spec["components"]["schemas"][name]},
            format_checker=FormatChecker(),
        )

    for name, valid in {
        "TaskListCreate": {"name": "Receipts", "kind": "personal"},
        "TaskMemberInvite": {"email": "alex@example.test", "version": 1},
        "WorkTaskCreate": {"title": "Check dates", "assignee_id": ID},
        "WorkTaskUpdate": {"version": 3, "done": True, "due_date": None},
    }.items():
        schema = validator(name)
        schema.validate(valid)
        for key in ("user_id", "owner_id", "tenant_id", "source_id", "roles", "run_id"):
            assert not schema.is_valid({**valid, key: ID})
        if "version" in valid:
            assert not schema.is_valid({k: v for k, v in valid.items() if k != "version"})
    update = validator("WorkTaskUpdate")
    for invalid in (
        {},
        {"version": 1},
        {"version": 0, "done": False},
        {"version": 1, "title": "  "},
        {"version": 1, "due_date": "2026-02-30"},
        {"version": 1, "assignee_id": None},
        {"version": 1, "notes": "x" * 4001},
    ):
        assert not update.is_valid(invalid)
    assert not validator("TaskListCreate").is_valid({"name": "Team", "kind": "public"})
    assert not validator("TaskMemberInvite").is_valid({"version": 1, "email": "empty"})
    assert "members" not in spec["components"]["schemas"]["TaskListSummary"]["properties"]
