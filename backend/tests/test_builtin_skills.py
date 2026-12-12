from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from app.core.errors import ValidationError
from app.services.skills.catalog import SkillCatalog, load_releases
from app.services.tools.registry import get_tool

TOOLS = frozenset({"search_passages", "find_documents", "read_document"})
TASKS = [
    ("Research the onboarding policy changes", "evidence-brief"),
    ("Write a literature scan of the materials on office ventilation", "literature-scan"),
    ("Compare Option A and Option B against the launch requirements", "option-comparison"),
    ("Compare versions of the travel policy", "change-comparison"),
    ("Extract fields from the supplier agreement", "field-extraction"),
    ("Extract action items from the review notes", "actions-owners"),
    ("Prepare a meeting brief for the project review", "meeting-brief"),
    ("Prepare a decision brief for approving the pilot", "decision-prep"),
    ("Draft an email about the revised onboarding dates", "grounded-email"),
    ("Draft a memo on the documentation policy", "grounded-memo"),
    ("Create a status report for the migration", "status-report"),
    ("Write an incident report for the synthetic service outage", "incident-report"),
    ("Analyze trends in monthly service volume", "trend-analysis"),
    ("Analyze the root cause of the reporting discrepancy", "root-cause"),
]


@pytest.mark.parametrize(("question", "expected"), TASKS)
def test_every_builtin_has_a_reachable_fixture(question: str, expected: str) -> None:
    catalog = SkillCatalog(load_releases())
    selection = catalog.choose(question, TOOLS)
    assert selection is not None
    assert selection.skill.id == expected
    assert selection.skill.version == 1
    assert selection.task == question
    assert selection.reason
    assert len(selection.prompt) <= 1_500
    assert all(get_tool(tool).read_only for tool in selection.skill.required_tools)


def test_catalog_is_complete_and_public_guide_matches() -> None:
    releases = load_releases()
    assert {skill.id for skill in releases} == {expected for _, expected in TASKS}
    assert len({skill.family for skill in releases}) == 7
    assert all(skill.instructions and skill.output and skill.evidence for skill in releases)
    root = Path(__file__).resolve().parents[2]
    guide = root / "frontend/src/features/skills/catalog.generated.json"
    assert json.loads(guide.read_text(encoding="utf-8")) == [
        skill.public_view() for skill in releases
    ]


@pytest.mark.parametrize(
    "question",
    ["Hello there", "She said: Draft an email on Friday", "What does 'compare versions' mean?"],
)
def test_unmatched_or_quoted_requests_leave_the_prompt_unchanged(question: str) -> None:
    assert SkillCatalog(load_releases()).choose(question, TOOLS) is None


@pytest.mark.parametrize(
    "question",
    [
        "/skill missing@1 check",
        "/skill evidence-brief@2 check",
        "/skill evidence-brief check",
        "/skill evidence-brief@1",
    ],
)
def test_unknown_or_malformed_explicit_pins_do_not_fall_back(question: str) -> None:
    with pytest.raises(ValidationError) as error:
        SkillCatalog(load_releases()).choose(question, TOOLS)
    assert error.value.code == "builtin_skill_unavailable"
    assert "evidence-brief" not in str(error.value)


def test_permissions_gate_implicit_and_explicit_without_widening() -> None:
    catalog = SkillCatalog(load_releases())
    tools = frozenset({"find_documents"})
    assert catalog.choose("Research the restricted pricing policy", tools) is None
    with pytest.raises(ValidationError) as error:
        catalog.choose("/skill evidence-brief@1 Research the restricted pricing policy", tools)
    assert error.value.code == "builtin_skill_unavailable"
    assert tools == frozenset({"find_documents"})


def test_legacy_assistant_read_aliases_satisfy_the_same_skill_requirement() -> None:
    catalog = SkillCatalog(load_releases())
    permitted = frozenset({"search_text", "get_document"})
    selected = catalog.choose("/skill option-comparison@1 Compare the plans", permitted)
    assert selected is not None
    assert selected.skill.id == "option-comparison"
    assert permitted == frozenset({"search_text", "get_document"})


def test_ambiguous_trigger_does_not_choose_a_skill() -> None:
    old = next(skill for skill in load_releases() if skill.id == "evidence-brief")
    ambiguous = replace(old, id="another-research-workflow")
    catalog = SkillCatalog((old, ambiguous))
    assert catalog.choose("Research project decisions", TOOLS) is None


def test_old_pins_and_active_version_rollback() -> None:
    old = next(skill for skill in load_releases() if skill.id == "evidence-brief")
    newer = replace(old, version=2)
    upgraded = SkillCatalog((old, newer))
    assert upgraded.choose("Research project decisions", TOOLS).skill.version == 2
    pinned = upgraded.choose("/skill evidence-brief@1 Research project decisions", TOOLS)
    assert pinned is not None
    assert pinned.skill.version == 1
    assert pinned.task == "Research project decisions"
    rolled_back = SkillCatalog((old, newer), active_versions={old.id: 1})
    assert rolled_back.choose("Research project decisions", TOOLS).skill.version == 1
    disabled = SkillCatalog((old, newer), active_versions={old.id: None})
    assert disabled.choose("Research project decisions", TOOLS) is None
    with pytest.raises(ValidationError, match="unavailable"):
        disabled.choose("/skill evidence-brief@1 Research project decisions", TOOLS)
    with pytest.raises(ValueError, match="unknown active skill release"):
        SkillCatalog((old, newer), active_versions={old.id: 3})
