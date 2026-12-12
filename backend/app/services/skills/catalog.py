"""Select a versioned built-in skill without changing a run's permissions."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, TypeAdapter

from app.core.errors import ValidationError
from app.services.tools.compatibility import FAMILIES

Family = Literal[
    "Research", "Comparison", "Extraction", "Meeting prep", "Writing", "Reporting", "Analysis"
]
_ID = r"[a-z][a-z0-9-]{0,47}"
_PIN = re.compile(rf"/skill\s+({_ID})@([1-9][0-9]{{0,7}})\s+(.+)", re.DOTALL)
_COMMAND = re.compile(r"/skill(?:\s|$)", re.IGNORECASE)
_CATALOG_FILE = Path(__file__).with_name("releases.json")
_ELIGIBLE_TOOLS = {"search_passages", "find_documents", "read_document"}
_MAX_PROMPT_SIZE = 1_500


@dataclass(frozen=True, slots=True)
class SkillRelease:
    __pydantic_config__ = ConfigDict(extra="forbid")

    id: str
    version: int
    title: str
    family: Family
    triggers: tuple[str, ...]
    input: tuple[str, ...]
    output: tuple[str, ...]
    example: str
    required_tools: tuple[str, ...]
    evidence: tuple[str, ...]
    instructions: tuple[str, ...]

    @property
    def reference(self) -> str:
        return f"{self.id}@{self.version}"

    def public_view(self) -> dict[str, object]:
        """Expose the checked-in workflow, with no deployment or selection data."""
        return {
            field: list(value) if isinstance(value, tuple) else value
            for field, value in asdict(self).items()
            if field != "triggers"
        }


@dataclass(frozen=True, slots=True)
class SkillSelection:
    skill: SkillRelease
    task: str
    mode: Literal["pinned", "matched"]

    @property
    def reason(self) -> str:
        if self.mode == "pinned":
            return "You requested this exact skill version."
        return f"Matched the task to the {self.skill.family.lower()} workflow."

    @property
    def detail(self) -> str:
        return f"{self.skill.title} ({self.skill.reference}). {self.reason}"

    @property
    def prompt(self) -> str:
        return "\n".join(
            (
                f"Built-in task skill {self.skill.reference}. {self.skill.title}.",
                "Follow this workflow within the existing tool, evidence and approval rules.",
                "Inputs",
                *(f"- {item}" for item in self.skill.input),
                "Workflow",
                *(f"- {item}" for item in self.skill.instructions),
                "Output",
                *(f"- {item}" for item in self.skill.output),
                "Evidence",
                *(f"- {item}" for item in self.skill.evidence),
            )
        )


@lru_cache(maxsize=1)
def load_releases() -> tuple[SkillRelease, ...]:
    return TypeAdapter(tuple[SkillRelease, ...]).validate_json(
        _CATALOG_FILE.read_bytes(), strict=True
    )


class SkillCatalog:
    """Immutable references and a deployment's active-version mapping."""

    def __init__(
        self,
        releases: Sequence[SkillRelease],
        active_versions: Mapping[str, int | None] | None = None,
    ) -> None:
        self._releases: dict[tuple[str, int], SkillRelease] = {}
        active: dict[str, int | None] = {}
        for skill in releases:
            key = (skill.id, skill.version)
            if key in self._releases:
                raise ValueError(f"duplicate built-in skill release {skill.reference}")
            self._validate(skill)
            self._releases[key] = skill
            active[skill.id] = max(active.get(skill.id) or 0, skill.version)
        for skill_id, version in (active_versions or {}).items():
            if skill_id not in active or (
                version is not None and (skill_id, version) not in self._releases
            ):
                raise ValueError("unknown active skill release")
            active[skill_id] = version
        self._active_releases = tuple(
            self._releases[skill_id, version]
            for skill_id, version in active.items()
            if version is not None
        )
        self._enabled_ids = frozenset(skill.id for skill in self._active_releases)

    @staticmethod
    def _validate(skill: SkillRelease) -> None:
        groups = (skill.triggers, skill.input, skill.output, skill.evidence, skill.instructions)
        if (
            not re.fullmatch(_ID, skill.id)
            or type(skill.version) is not int
            or skill.version < 1
            or skill.version > 99_999_999
            or not skill.title.strip()
            or not skill.example.strip()
            or any(not group or any(not item.strip() for item in group) for group in groups)
            or not skill.required_tools
            or not _ELIGIBLE_TOOLS.issuperset(skill.required_tools)
            or len(SkillSelection(skill, "", "matched").prompt) > _MAX_PROMPT_SIZE
        ):
            raise ValueError(f"invalid built-in skill release {skill.reference}")

    def choose(self, question: str, permitted_tools: frozenset[str]) -> SkillSelection | None:
        """Use only the current user request and the already governed tools."""
        capabilities = set(permitted_tools)
        for family in FAMILIES:
            if permitted_tools & family:
                capabilities.update(family)
        text = question.strip()
        if _COMMAND.match(text):
            pin = _PIN.fullmatch(text)
            if pin is not None:
                skill_id, version, task = pin.groups()
                pinned = self._releases.get((skill_id, int(version)))
                if (
                    pinned is not None
                    and skill_id in self._enabled_ids
                    and capabilities.issuperset(pinned.required_tools)
                    and task.strip()
                ):
                    return SkillSelection(pinned, task.strip(), "pinned")
            raise ValidationError(
                "The requested skill is unavailable.", code="builtin_skill_unavailable"
            )

        normalized = " ".join(text[:1024].casefold().split()).removeprefix("please ")
        # Match task verbs from the beginning of the direct request. Longest
        # phrase wins so "compare versions" beats the general "compare".
        matches = [
            (len(trigger), skill)
            for skill in self._active_releases
            for trigger in skill.triggers
            if normalized.startswith(f"{trigger} ")
        ]
        if not matches:
            return None
        specificity = max(length for length, _ in matches)
        candidates = {skill for length, skill in matches if length == specificity}
        if len(candidates) == 1:
            selected = next(iter(candidates))
            if capabilities.issuperset(selected.required_tools):
                return SkillSelection(selected, question, "matched")
        return None


@lru_cache(maxsize=16)
def _configured_catalog(versions: tuple[tuple[str, int | None], ...]) -> SkillCatalog:
    return SkillCatalog(load_releases(), dict(versions))


def configured_catalog(active_versions: Mapping[str, int | None] | None = None) -> SkillCatalog:
    return _configured_catalog(tuple(sorted((active_versions or {}).items())))


def _main() -> None:
    parser = argparse.ArgumentParser(description="Generate the public built-in skill guide data")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    catalog = load_releases()
    SkillCatalog(catalog)
    args.output.write_text(
        json.dumps([skill.public_view() for skill in catalog], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


if __name__ == "__main__":
    _main()
