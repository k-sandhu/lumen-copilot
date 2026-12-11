"""The backend image installs exactly the locked dependency set (#946).

`backend/Dockerfile` used to run `uv pip compile pyproject.toml` at build
time, re-resolving every transitive dependency against that day's PyPI while CI
tested `uv.lock` (`uv sync --locked`). On 2026-12-11 a cold build resolved
kombu 5.7.0 (lock: 5.6.2), which requires redis-py >= 6.1 against the pinned
5.2.1, and the worker crash-looped with `kombu.exceptions.VersionMismatch`.

These tests read the Dockerfile as text, so they cannot prove a build works.
`scripts/smoke-backend-build.py --images` and the runbook's lockfile check
cover the real build.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

BACKEND = Path(__file__).parents[1]


def _instructions() -> list[str]:
    """Dockerfile instructions with comments dropped and continuations joined."""
    text = (BACKEND / "Dockerfile").read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    joined = re.sub(r"\\\n", " ", "\n".join(lines))
    return [" ".join(line.split()) for line in joined.splitlines() if line.strip()]


def _dependency_install() -> str:
    runs = [i for i in _instructions() if i.startswith("RUN ") and "uv pip install" in i]
    assert len(runs) == 1, f"expected one dependency-install RUN, found {runs}"
    return runs[0]


def test_image_never_re_resolves_dependencies() -> None:
    for instruction in _instructions():
        assert "pip compile" not in instruction, instruction
        assert "uv lock" not in instruction or "--locked" in instruction, instruction


def test_lockfile_is_copied_before_the_install() -> None:
    instructions = _instructions()
    install = instructions.index(_dependency_install())
    copies = [
        i
        for i, instruction in enumerate(instructions[:install])
        if instruction.startswith("COPY ") and "uv.lock" in instruction.split()
    ]
    assert copies, "uv.lock must be COPY'd into the image before dependencies install"


def test_install_uses_the_locked_hashed_runtime_set() -> None:
    run = _dependency_install()
    export = run.split("&&")[0]
    assert "uv export" in export, run
    # --locked fails the build when pyproject.toml drifted from uv.lock;
    # --frozen would silently install a stale lock.
    assert "--locked" in export, run
    assert "--frozen" not in export, run
    # The image ships runtime deps only: never the dev extra, never the
    # project itself (its source is COPY'd and run from WORKDIR).
    assert "--no-emit-project" in export, run
    assert "--extra" not in export and "--all-extras" not in export, run
    assert "--no-hashes" not in export, run
    assert "--require-hashes" in run, run
    assert "--system" in run and "--compile-bytecode" in run, run


def test_dockerignore_keeps_the_lockfile_in_the_build_context() -> None:
    patterns = [
        line.strip()
        for line in (BACKEND / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    for pattern in patterns:
        assert not Path("uv.lock").match(pattern.lstrip("/").removeprefix("**/")), pattern


def _locked_versions() -> dict[str, tuple[int, ...]]:
    lock = tomllib.loads((BACKEND / "uv.lock").read_text(encoding="utf-8"))
    return {
        package["name"]: tuple(int(part) for part in re.findall(r"\d+", package["version"])[:3])
        for package in lock["package"]
        if "version" in package
    }


def test_locked_kombu_accepts_the_locked_redis_client() -> None:
    versions = _locked_versions()
    # kombu >= 5.7 refuses redis-py < 6.1 at import of its Redis transport.
    if versions["kombu"] >= (5, 7):
        assert versions["redis"] >= (6, 1), versions
