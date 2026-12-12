"""Immutable, hash-verified Python runtime profile manifests (#1067, ADR-0038 §5)."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_DIGEST_REF = re.compile(r"@sha256:[0-9a-f]{64}$")
_PROFILE_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")

CANONICAL_MANIFEST_FIELDS = (
    "schema_version",
    "profile_id",
    "aliases",
    "display_name",
    "description",
    "python_version",
    "abi",
    "platform",
    "base_image",
    "image_reference",
    "allow_runtime_installs",
    "duckdb_external_access",
    "packages",
    "sbom",
)

_BUNDLED_MANIFESTS_DIR = Path(__file__).resolve().parent / "profile_manifests"


class ProfileVerificationError(ValueError):
    """A runtime profile manifest or profile selection failed fail-closed verification."""


@dataclass(frozen=True, slots=True)
class LockedProfilePackage:
    """One hash-pinned wheel entry inside an immutable runtime profile."""

    name: str
    version: str
    filename: str
    sha256: str
    requires: tuple[str, ...]
    purl: str

    def to_resolved_record(self) -> dict[str, str]:
        return {"name": self.name, "version": self.version, "sha256": self.sha256}

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "version": self.version,
            "filename": self.filename,
            "sha256": self.sha256,
            "requires": list(self.requires),
            "purl": self.purl,
        }


@dataclass(frozen=True, slots=True)
class RuntimeProfileManifest:
    """Verified immutable Python runtime profile and SBOM metadata."""

    schema_version: int
    profile_id: str
    aliases: tuple[str, ...]
    display_name: str
    description: str
    python_version: str
    abi: str
    platform: str
    base_image: str
    image_reference: str
    allow_runtime_installs: bool
    duckdb_external_access: bool
    packages: tuple[LockedProfilePackage, ...]
    manifest_sha256: str
    sbom: Mapping[str, object]

    def resolved_manifest(self) -> list[dict[str, str]]:
        return [pkg.to_resolved_record() for pkg in self.packages]

    def to_summary(self) -> dict[str, object]:
        return {
            "profile_id": self.profile_id,
            "aliases": list(self.aliases),
            "display_name": self.display_name,
            "description": self.description,
            "python_version": self.python_version,
            "abi": self.abi,
            "platform": self.platform,
            "base_image": self.base_image,
            "image_reference": self.image_reference,
            "allow_runtime_installs": self.allow_runtime_installs,
            "duckdb_external_access": self.duckdb_external_access,
            "manifest_sha256": self.manifest_sha256,
            "sbom": dict(self.sbom),
            "packages": [pkg.to_dict() for pkg in self.packages],
        }


def compute_manifest_sha256(raw: Mapping[str, Any]) -> str:
    """Compute the canonical SHA-256 digest of a runtime profile manifest payload."""
    missing = [field for field in CANONICAL_MANIFEST_FIELDS if field not in raw]
    if missing:
        raise ProfileVerificationError(
            f"runtime profile manifest missing required fields: {', '.join(missing)}"
        )
    payload = {field: raw[field] for field in CANONICAL_MANIFEST_FIELDS}
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _validate_wheel_filename(filename: str, expected_name: str, expected_version: str) -> None:
    if not filename.endswith(".whl") or "/" in filename or "\\" in filename:
        raise ProfileVerificationError(
            f"runtime profile artifact {filename!r} must be a binary wheel (.whl)"
        )
    parts = filename[:-4].split("-")
    if len(parts) < 5:
        raise ProfileVerificationError(f"invalid PEP-427 wheel filename: {filename!r}")
    wheel_name = canonicalize_name(parts[0])
    wheel_version = parts[1]
    if wheel_name != expected_name:
        raise ProfileVerificationError(
            f"wheel filename {filename!r} distribution {wheel_name!r} "
            f"does not match {expected_name!r}"
        )
    if wheel_version != expected_version:
        raise ProfileVerificationError(
            f"wheel filename {filename!r} version {wheel_version!r} "
            f"does not match {expected_version!r}"
        )


def verify_profile_manifest(raw: Mapping[str, Any]) -> RuntimeProfileManifest:
    """Validate and hash-verify a runtime profile manifest fail-closed."""
    if not isinstance(raw, Mapping):
        raise ProfileVerificationError("runtime profile manifest must be a JSON object")

    declared_digest = raw.get("manifest_sha256")
    if not isinstance(declared_digest, str) or _SHA256_HEX.fullmatch(declared_digest) is None:
        raise ProfileVerificationError("runtime profile manifest has a missing or invalid sha256")

    computed_digest = compute_manifest_sha256(raw)
    if computed_digest != declared_digest:
        raise ProfileVerificationError(
            "runtime profile manifest hash mismatch: manifest was tampered with"
        )

    schema_version = raw["schema_version"]
    if schema_version != 1 or isinstance(schema_version, bool):
        raise ProfileVerificationError(
            f"unsupported runtime profile schema_version: {schema_version!r}"
        )

    profile_id = raw["profile_id"]
    if not isinstance(profile_id, str) or _PROFILE_ID.fullmatch(profile_id) is None:
        raise ProfileVerificationError(f"invalid runtime profile_id: {profile_id!r}")

    raw_aliases = raw["aliases"]
    if not isinstance(raw_aliases, list) or not all(
        isinstance(alias, str) and _PROFILE_ID.fullmatch(alias) is not None for alias in raw_aliases
    ):
        raise ProfileVerificationError("runtime profile aliases must be valid profile identifiers")
    aliases = tuple(raw_aliases)

    base_image = raw["base_image"]
    if not isinstance(base_image, str) or _DIGEST_REF.search(base_image) is None:
        raise ProfileVerificationError(
            "runtime profile base_image must be digest-pinned with @sha256:<64 hex>"
        )

    image_reference = raw["image_reference"]
    if (
        not isinstance(image_reference, str)
        or not image_reference.strip()
        or ":latest" in image_reference
    ):
        raise ProfileVerificationError(
            "runtime profile image_reference must be pinned and never :latest"
        )

    allow_runtime_installs = raw["allow_runtime_installs"]
    duckdb_external_access = raw["duckdb_external_access"]
    if not isinstance(allow_runtime_installs, bool) or not isinstance(duckdb_external_access, bool):
        raise ProfileVerificationError("runtime profile boolean flags must be booleans")
    if duckdb_external_access:
        raise ProfileVerificationError(
            "runtime profile cannot enable DuckDB external access inside sandbox"
        )

    raw_packages = raw["packages"]
    if not isinstance(raw_packages, list) or not raw_packages:
        raise ProfileVerificationError(
            "runtime profile must declare a non-empty locked package closure"
        )

    packages: list[LockedProfilePackage] = []
    seen_names: set[str] = set()
    for entry in raw_packages:
        if not isinstance(entry, Mapping):
            raise ProfileVerificationError("runtime profile package entry must be an object")
        name_raw = entry.get("name")
        version_raw = entry.get("version")
        filename_raw = entry.get("filename")
        sha256_raw = entry.get("sha256")
        requires_raw = entry.get("requires", [])
        purl_raw = entry.get("purl")
        if not all(
            isinstance(item, str) and item.strip()
            for item in (name_raw, version_raw, filename_raw, sha256_raw, purl_raw)
        ):
            raise ProfileVerificationError(
                "runtime profile package entry is missing required fields"
            )
        assert isinstance(name_raw, str)
        assert isinstance(version_raw, str)
        assert isinstance(filename_raw, str)
        assert isinstance(sha256_raw, str)
        assert isinstance(purl_raw, str)

        canonical = canonicalize_name(name_raw)
        if canonical != name_raw:
            raise ProfileVerificationError(
                f"runtime profile package name {name_raw!r} must be PEP-503 "
                f"canonical ({canonical!r})"
            )
        if canonical in seen_names:
            raise ProfileVerificationError(f"duplicate package {canonical!r} in runtime profile")
        seen_names.add(canonical)
        try:
            Version(version_raw)
        except InvalidVersion as exc:
            raise ProfileVerificationError(
                f"invalid package version {version_raw!r} for {canonical!r}"
            ) from exc
        if _SHA256_HEX.fullmatch(sha256_raw) is None:
            raise ProfileVerificationError(
                f"package {canonical!r} has missing or malformed sha256 hash"
            )
        _validate_wheel_filename(filename_raw, canonical, version_raw)
        if not isinstance(requires_raw, list) or not all(
            isinstance(dep, str) and dep.strip() for dep in requires_raw
        ):
            raise ProfileVerificationError(f"invalid requires list for package {canonical!r}")
        requires = tuple(canonicalize_name(dep) for dep in requires_raw)
        packages.append(
            LockedProfilePackage(
                name=canonical,
                version=version_raw,
                filename=filename_raw,
                sha256=sha256_raw,
                requires=requires,
                purl=purl_raw,
            )
        )

    # Verify transitive closure completeness: every declared dependency is in the manifest.
    for pkg in packages:
        missing_deps = [dep for dep in pkg.requires if dep not in seen_names]
        if missing_deps:
            raise ProfileVerificationError(
                f"runtime profile {profile_id!r} has incomplete closure: "
                f"{pkg.name!r} requires missing {', '.join(missing_deps)}"
            )

    sbom = raw["sbom"]
    if not isinstance(sbom, Mapping):
        raise ProfileVerificationError("runtime profile sbom must be an object")
    if sbom.get("component_count") != len(packages):
        raise ProfileVerificationError(
            "runtime profile sbom component_count does not match packages"
        )

    return RuntimeProfileManifest(
        schema_version=schema_version,
        profile_id=profile_id,
        aliases=aliases,
        display_name=str(raw["display_name"]),
        description=str(raw["description"]),
        python_version=str(raw["python_version"]),
        abi=str(raw["abi"]),
        platform=str(raw["platform"]),
        base_image=base_image,
        image_reference=image_reference,
        allow_runtime_installs=allow_runtime_installs,
        duckdb_external_access=duckdb_external_access,
        packages=tuple(packages),
        manifest_sha256=declared_digest,
        sbom=dict(sbom),
    )


class RuntimeProfileRegistry:
    """Immutable, hash-verified catalog of curated Python runtime profiles."""

    def __init__(self, manifests: tuple[RuntimeProfileManifest, ...]) -> None:
        by_id: dict[str, RuntimeProfileManifest] = {}
        by_alias: dict[str, RuntimeProfileManifest] = {}
        for manifest in manifests:
            if manifest.profile_id in by_id or manifest.profile_id in by_alias:
                raise ProfileVerificationError(
                    f"duplicate runtime profile identifier: {manifest.profile_id!r}"
                )
            by_id[manifest.profile_id] = manifest
            for alias in manifest.aliases:
                if alias in by_id or alias in by_alias:
                    raise ProfileVerificationError(f"duplicate runtime profile alias: {alias!r}")
                by_alias[alias] = manifest
        self._manifests = manifests
        self._by_id = by_id
        self._by_alias = by_alias

    @classmethod
    def load(cls, directory: Path | None = None) -> RuntimeProfileRegistry:
        """Load and verify all profile manifests from disk fail-closed."""
        if directory is None:
            override = os.getenv("SANDBOX_RUNTIME_PROFILES_DIR", "").strip()
            directory = Path(override) if override else _BUNDLED_MANIFESTS_DIR
        if not directory.is_dir():
            raise ProfileVerificationError("runtime profiles directory is unavailable")
        paths = sorted(directory.glob("*.json"))
        if not paths:
            raise ProfileVerificationError("no runtime profile manifests found")
        manifests: list[RuntimeProfileManifest] = []
        for path in paths:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ProfileVerificationError(
                    f"could not read runtime profile manifest {path.name!r}"
                ) from exc
            manifests.append(verify_profile_manifest(raw))
        return cls(tuple(manifests))

    def resolve(self, profile_id: str) -> RuntimeProfileManifest:
        """Resolve a profile id or alias; unknown profiles fail closed."""
        key = profile_id.strip().lower()
        found = self._by_id.get(key) or self._by_alias.get(key)
        if found is None:
            raise ProfileVerificationError(f"unknown sandbox runtime profile: {profile_id!r}")
        return found

    def list_profiles(self) -> tuple[RuntimeProfileManifest, ...]:
        return self._manifests
