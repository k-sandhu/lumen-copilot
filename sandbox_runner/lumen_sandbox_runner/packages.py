"""Hash-locked interactive package closure resolver and wheelhouse verifier (#1067).

Closes ADR-0013 line 71 and implements ADR-0038 §5 for interactive installs:

* Requested PEP-508 packages are resolved against an admin-curated, hash-pinned
  lockfile closure (matching Python version, ABI, platform, and PEP-503 canonical
  distribution names).
* The ENTIRE resolved closure (direct + transitive dependencies) is checked against
  the tenant's deny list (including legacy versioned denials from #938) BEFORE any
  wheel is downloaded or staged into the container.
* Generates a complete hash-locked ``requirements.lock.txt`` carrying exact
  ``name==version --hash=sha256:...`` entries and ZERO model-provided unpinned CLI
  arguments.
* Verifies every staged wheel in the wheelhouse (wheel-only — sdists refused,
  exact closure parity — no missing or unexpected wheels, SHA-256 verification of
  every wheel byte-for-byte against the lockfile) BEFORE copying into the container.
* Missing lockfile, unknown distribution, missing hash, hash mismatch, denied
  dependency, ABI/platform mismatch, or sdist artifact fails closed.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_DISTRIBUTION_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_HASH_TOKEN = re.compile(r"--hash=sha256:([0-9a-f]{64})\b")


class PackageLockError(ValueError):
    """A package lockfile, closure resolution, or wheel verification failed closed."""


def wheel_distribution(filename: str) -> str:
    """PEP-427 distribution name from a wheel filename, PEP-503 canonicalized."""
    stem = filename[:-4] if filename.endswith(".whl") else filename
    return canonicalize_name(stem.split("-", 1)[0])


def parse_wheel_tags(filename: str) -> tuple[str, str, str, str, str]:
    """Parse ``(canonical_name, version, python_tag, abi_tag, platform_tag)`` from a ``.whl``."""
    if not filename.endswith(".whl") or "/" in filename or "\\" in filename:
        raise PackageLockError(f"artifact {filename!r} is not a binary wheel (.whl)")
    parts = filename[:-4].split("-")
    # PEP 427: {dist}-{ver}(-{build})?-{py}-{abi}-{platform}
    if len(parts) not in (5, 6):
        raise PackageLockError(f"invalid PEP-427 wheel filename: {filename!r}")
    name = canonicalize_name(parts[0])
    version = parts[1]
    python_tag, abi_tag, platform_tag = parts[-3], parts[-2], parts[-1]
    return name, version, python_tag, abi_tag, platform_tag


def _wheel_compatible(
    python_tag: str,
    abi_tag: str,
    platform_tag: str,
    *,
    target_python: str,
    target_abi: str,
    target_platform: str,
) -> bool:
    """Check whether a wheel's PEP-425 tags match the sandbox runtime target."""
    major_minor = "".join(target_python.split(".")[:2])
    expected_py_tags = {
        "py3",
        "py2.py3",
        f"cp{major_minor}",
        f"py{major_minor}",
    }
    py_parts = set(python_tag.split("."))
    # Allow abi3 wheels targeting an earlier cp3x minor (e.g. cp39-abi3 on cp312).
    py_ok = bool(py_parts & expected_py_tags) or (
        abi_tag == "abi3" and any(tag.startswith("cp3") for tag in py_parts)
    )
    if not py_ok:
        return False

    abi_parts = set(abi_tag.split("."))
    if not (abi_parts & {"none", "abi3", target_abi}):
        return False

    plat_parts = set(platform_tag.split("."))
    if "any" in plat_parts or target_platform in plat_parts:
        return True
    # manylinux wheels targeting the same architecture (e.g. manylinux_2_17_x86_64)
    if target_platform.endswith("_x86_64") and any(
        part.startswith("manylinux") and part.endswith("_x86_64") for part in plat_parts
    ):
        return True
    if target_platform.endswith("_aarch64") and any(
        part.startswith("manylinux") and part.endswith("_aarch64") for part in plat_parts
    ):
        return True
    return False


@dataclass(frozen=True, slots=True)
class LockedWheelEntry:
    """One hash-pinned wheel in an admin-curated package lockfile."""

    name: str
    version: str
    hashes: tuple[str, ...]
    requires: tuple[str, ...] = ()
    filename: str | None = None

    def matches_target(self, *, python_version: str, abi: str, platform: str) -> bool:
        if self.filename is None:
            return True
        _, _, py_tag, abi_tag, plat_tag = parse_wheel_tags(self.filename)
        return _wheel_compatible(
            py_tag,
            abi_tag,
            plat_tag,
            target_python=python_version,
            target_abi=abi,
            target_platform=platform,
        )


@dataclass(frozen=True, slots=True)
class ResolvedClosure:
    """Complete, deny-checked, hash-locked package closure ready for offline install."""

    entries: tuple[LockedWheelEntry, ...]
    denied_names: frozenset[str]

    def requirements_text(self) -> str:
        """Render a complete pip ``--require-hashes`` requirements file.

        Contains ONLY exact ``name==version --hash=sha256:...`` pins from the
        curated lockfile — never raw model-provided requirement strings.
        """
        lines: list[str] = []
        for entry in self.entries:
            hash_args = " ".join(f"--hash=sha256:{digest}" for digest in entry.hashes)
            lines.append(f"{entry.name}=={entry.version} {hash_args}")
        return "\n".join(lines) + "\n"

    def expected_by_name(self) -> dict[str, LockedWheelEntry]:
        return {entry.name: entry for entry in self.entries}

    def verify_wheelhouse(
        self,
        wheelhouse: Path,
        *,
        python_version: str = "3.12",
        abi: str = "cp312",
        platform: str = "manylinux_2_17_x86_64",
    ) -> list[dict[str, str]]:
        """Verify every staged wheel byte-for-byte before copying into a container.

        Enforces fail-closed:
        1. Wheel-only (any sdist ``.tar.gz``/``.zip`` or unknown file is refused).
        2. No denied distribution anywhere in the wheelhouse (#938).
        3. Exact closure parity (no unexpected wheels, no missing wheels).
        4. Exact version + PEP-425 tag compatibility + SHA-256 hash match.
        """
        expected = self.expected_by_name()
        seen: set[str] = set()
        resolved: list[dict[str, str]] = []

        for item in sorted(wheelhouse.iterdir()):
            if item.name == "requirements.lock.txt":
                continue
            if not item.is_file() or not item.name.endswith(".whl"):
                raise PackageLockError(
                    f"non-wheel artifact {item.name!r} is forbidden in hash-locked wheelhouse"
                )
            name, version, py_tag, abi_tag, plat_tag = parse_wheel_tags(item.name)
            if name in self.denied_names:
                raise PackageLockError(
                    f"package {name!r} is denied for this tenant and was resolved as a dependency"
                )
            entry = expected.get(name)
            if entry is None:
                raise PackageLockError(
                    f"unexpected wheel {item.name!r} is not in the hash-locked closure"
                )
            if version != entry.version:
                raise PackageLockError(
                    f"wheel {item.name!r} version {version!r} does not match "
                    f"locked {entry.version!r}"
                )
            if entry.filename is not None and item.name != entry.filename:
                raise PackageLockError(
                    f"wheel filename {item.name!r} does not match locked {entry.filename!r}"
                )
            if not _wheel_compatible(
                py_tag,
                abi_tag,
                plat_tag,
                target_python=python_version,
                target_abi=abi,
                target_platform=platform,
            ):
                raise PackageLockError(
                    f"wheel {item.name!r} is incompatible with sandbox target "
                    f"({python_version}/{abi}/{platform})"
                )
            digest = hashlib.sha256()
            with item.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
            actual_sha256 = digest.hexdigest()
            if actual_sha256 not in entry.hashes:
                raise PackageLockError(
                    f"hash mismatch for wheel {item.name!r}: artifact failed SHA-256 verification"
                )
            if name in seen:
                raise PackageLockError(f"duplicate wheel for {name!r} in wheelhouse")
            seen.add(name)
            resolved.append({"name": name, "version": version, "sha256": actual_sha256})

        missing = sorted(set(expected) - seen)
        if missing:
            raise PackageLockError(
                f"wheelhouse is missing hash-locked packages: {', '.join(missing)}"
            )
        return resolved


def parse_denied_names(denied: Iterable[str]) -> frozenset[str]:
    """Parse tenant deny entries to canonical distribution names, failing closed (#938)."""
    names: set[str] = set()
    for value in denied:
        stripped = value.strip()
        if not stripped:
            continue
        try:
            parsed = Requirement(stripped)
        except InvalidRequirement as exc:
            raise PackageLockError(
                "The tenant's package deny list contains an unrecognised distribution name."
            ) from exc
        names.add(canonicalize_name(parsed.name))
    return frozenset(names)


class PackageLockfile:
    """Admin-curated, hash-pinned package lockfile for interactive installs (#1067)."""

    def __init__(
        self,
        entries: Mapping[str, LockedWheelEntry],
        *,
        python_version: str = "3.12",
        abi: str = "cp312",
        platform: str = "manylinux_2_17_x86_64",
    ) -> None:
        if not entries:
            raise PackageLockError("package lockfile must contain at least one locked package")
        self._entries = dict(entries)
        self.python_version = python_version
        self.abi = abi
        self.platform = platform

    @classmethod
    def from_file(cls, path: Path) -> PackageLockfile:
        """Load a curated JSON lockfile or pip ``--hash=sha256:...`` requirements lockfile."""
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise PackageLockError(f"package lockfile could not be read: {path}") from exc
        if path.suffix.lower() == ".json":
            try:
                raw = json.loads(text)
            except json.JSONDecodeError as exc:
                raise PackageLockError("package lockfile is not valid JSON") from exc
            return cls.from_json_data(raw)
        return cls.from_requirements_text(text)

    @classmethod
    def from_json_data(cls, raw: Mapping[str, Any]) -> PackageLockfile:
        if not isinstance(raw, Mapping):
            raise PackageLockError("JSON package lockfile must be an object")
        py_ver = str(raw.get("python_version") or "3.12")
        abi = str(raw.get("abi") or "cp312")
        platform = str(raw.get("platform") or "manylinux_2_17_x86_64")
        raw_packages = raw.get("packages")
        if not isinstance(raw_packages, list) or not raw_packages:
            raise PackageLockError("JSON package lockfile must declare a non-empty packages list")
        entries: dict[str, LockedWheelEntry] = {}
        for item in raw_packages:
            if not isinstance(item, Mapping):
                raise PackageLockError("lockfile package entry must be an object")
            name_raw = item.get("name")
            version_raw = item.get("version")
            if not isinstance(name_raw, str) or not isinstance(version_raw, str):
                raise PackageLockError("lockfile package entry requires name and version")
            name = canonicalize_name(name_raw.strip())
            try:
                Version(version_raw.strip())
            except InvalidVersion as exc:
                raise PackageLockError(f"invalid version {version_raw!r} for {name!r}") from exc
            raw_hashes: list[str] = []
            if "sha256" in item and item["sha256"] is not None:
                raw_hashes.append(str(item["sha256"]))
            if "hashes" in item and item["hashes"] is not None:
                if not isinstance(item["hashes"], list):
                    raise PackageLockError(f"invalid hashes field for {name!r}")
                raw_hashes.extend(str(h) for h in item["hashes"])
            cleaned_hashes: list[str] = []
            for h in raw_hashes:
                h_clean = h.strip().removeprefix("sha256:")
                if _SHA256_HEX.fullmatch(h_clean) is None:
                    raise PackageLockError(f"package {name!r} has an invalid sha256 hash")
                if h_clean not in cleaned_hashes:
                    cleaned_hashes.append(h_clean)
            if not cleaned_hashes:
                raise PackageLockError(f"package {name!r} is missing required sha256 hash")
            filename_raw = item.get("filename")
            filename: str | None = None
            if filename_raw is not None:
                if not isinstance(filename_raw, str):
                    raise PackageLockError(f"invalid filename for {name!r}")
                w_name, w_ver, _, _, _ = parse_wheel_tags(filename_raw)
                if w_name != name or w_ver != version_raw.strip():
                    raise PackageLockError(
                        f"lockfile filename {filename_raw!r} does not match {name}=={version_raw}"
                    )
                filename = filename_raw
            requires_raw = item.get("requires", [])
            if not isinstance(requires_raw, list) or not all(
                isinstance(dep, str) and dep.strip() for dep in requires_raw
            ):
                raise PackageLockError(f"invalid requires list for {name!r}")
            if name in entries:
                raise PackageLockError(f"duplicate lockfile entry for {name!r}")
            entries[name] = LockedWheelEntry(
                name=name,
                version=version_raw.strip(),
                hashes=tuple(cleaned_hashes),
                requires=tuple(canonicalize_name(dep.strip()) for dep in requires_raw),
                filename=filename,
            )
        return cls(entries, python_version=py_ver, abi=abi, platform=platform)

    @classmethod
    def from_requirements_text(cls, text: str) -> PackageLockfile:
        """Parse pip-style hash-locked requirements text (strictly rejecting unpinned/unhashed)."""
        # Join backslash-continued lines first.
        joined_lines: list[str] = []
        buffer = ""
        for raw_line in text.splitlines():
            stripped = raw_line.split("#", 1)[0].strip()
            if not stripped:
                continue
            if stripped.endswith("\\"):
                buffer += stripped[:-1].strip() + " "
                continue
            joined_lines.append((buffer + stripped).strip())
            buffer = ""
        if buffer.strip():
            joined_lines.append(buffer.strip())

        entries: dict[str, LockedWheelEntry] = {}
        for line in joined_lines:
            if line.startswith("-"):
                raise PackageLockError(f"unsupported pip option in package lockfile: {line!r}")
            hashes = tuple(_HASH_TOKEN.findall(line))
            req_part = _HASH_TOKEN.sub("", line).strip()
            if "--hash=" in req_part:
                raise PackageLockError(f"unsupported or malformed hash algorithm in {line!r}")
            if not hashes:
                raise PackageLockError(
                    f"lockfile requirement {req_part!r} is missing required --hash=sha256:..."
                )
            try:
                parsed = Requirement(req_part)
            except InvalidRequirement as exc:
                raise PackageLockError(f"invalid requirement in lockfile: {req_part!r}") from exc
            if parsed.url is not None:
                raise PackageLockError("direct URL packages are forbidden in package lockfile")
            pins = [spec.version for spec in parsed.specifier if spec.operator == "=="]
            if len(pins) != 1 or len(parsed.specifier) != 1:
                raise PackageLockError(
                    f"lockfile requirement {req_part!r} must be pinned with exact '=='"
                )
            name = canonicalize_name(parsed.name)
            if name in entries:
                raise PackageLockError(f"duplicate lockfile entry for {name!r}")
            entries[name] = LockedWheelEntry(
                name=name,
                version=pins[0],
                hashes=hashes,
            )
        return cls(entries)

    def resolve_closure(
        self,
        requested: Sequence[str],
        *,
        denied: Sequence[str] = (),
        python_version: str | None = None,
        abi: str | None = None,
        platform: str | None = None,
    ) -> ResolvedClosure:
        """Resolve requested packages against this lockfile and enforce tenant denials."""
        target_py = python_version or self.python_version
        target_abi = abi or self.abi
        target_plat = platform or self.platform
        denied_names = parse_denied_names(denied)

        roots: list[str] = []
        for raw in requested:
            try:
                parsed = Requirement(raw)
            except InvalidRequirement as exc:
                raise PackageLockError("invalid package requirement") from exc
            if parsed.url is not None:
                raise PackageLockError("direct URL packages are not permitted")
            if not _DISTRIBUTION_NAME.fullmatch(parsed.name):
                raise PackageLockError("invalid package distribution name")
            name = canonicalize_name(parsed.name)
            entry = self._entries.get(name)
            if entry is None:
                raise PackageLockError(
                    f"package {name!r} is not present in the curated hash-pinned lockfile"
                )
            if parsed.specifier and not parsed.specifier.contains(
                Version(entry.version), prereleases=True
            ):
                raise PackageLockError(
                    f"locked version {entry.version} of {name!r} does not satisfy {raw!r}"
                )
            roots.append(name)

        # Walk the full transitive closure in deterministic order.
        closure: dict[str, LockedWheelEntry] = {}
        queue = list(roots)
        while queue:
            current = queue.pop(0)
            if current in closure:
                continue
            entry = self._entries.get(current)
            if entry is None:
                raise PackageLockError(
                    f"transitive dependency {current!r} is missing from the curated lockfile"
                )
            if not entry.matches_target(
                python_version=target_py, abi=target_abi, platform=target_plat
            ):
                raise PackageLockError(
                    f"locked wheel for {current!r} is incompatible with target "
                    f"({target_py}/{target_abi}/{target_plat})"
                )
            closure[current] = entry
            for dep in entry.requires:
                if dep not in closure:
                    queue.append(dep)

        # Enforce tenant deny list (including #938 legacy entries) across the ENTIRE closure.
        for name in sorted(closure):
            if name in denied_names:
                raise PackageLockError(
                    f"package {name!r} is denied for this tenant and was resolved as a dependency"
                )

        ordered = tuple(closure[name] for name in sorted(closure))
        return ResolvedClosure(entries=ordered, denied_names=denied_names)


def stage_wheels_from_local_wheelhouse(
    closure: ResolvedClosure, source_dir: Path, destination: Path
) -> None:
    """Copy exact locked wheels from a pre-staged local wheelhouse (zero network)."""
    if not source_dir.is_dir():
        raise PackageLockError("configured local wheelhouse directory is unavailable")
    by_name: dict[str, list[Path]] = {}
    for wheel in sorted(source_dir.glob("*.whl")):
        by_name.setdefault(wheel_distribution(wheel.name), []).append(wheel)

    for entry in closure.entries:
        if entry.filename is not None:
            candidate = source_dir / entry.filename
            if not candidate.is_file():
                raise PackageLockError(
                    f"locked wheel {entry.filename!r} is missing from local wheelhouse"
                )
            shutil.copy2(candidate, destination / candidate.name)
            continue
        candidates = [
            path
            for path in by_name.get(entry.name, [])
            if parse_wheel_tags(path.name)[1] == entry.version
        ]
        if len(candidates) != 1:
            raise PackageLockError(
                f"locked wheel for {entry.name}=={entry.version} is missing or ambiguous "
                "in local wheelhouse"
            )
        shutil.copy2(candidates[0], destination / candidates[0].name)
