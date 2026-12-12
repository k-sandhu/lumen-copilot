"""Immutable, hash-verified Python analytical runtime profile catalog (#1067, ADR-0038 §5).

Pure domain value objects and fail-closed SHA-256 manifest verification for the
curated sandbox execution profiles (``base`` and ``python-data-science`` / ``analytics``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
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

_MANIFESTS_DIR = Path(__file__).resolve().parent / "profile_manifests"


class RuntimeProfileError(ValueError):
    """Raised fail-closed when a runtime profile is unknown or fails hash verification."""


@dataclass(frozen=True, slots=True)
class LockedRuntimePackage:
    """One hash-locked wheel inside an immutable runtime profile."""

    name: str
    version: str
    filename: str
    sha256: str
    requires: tuple[str, ...]
    purl: str

    def to_resolved_record(self) -> dict[str, str]:
        return {"name": self.name, "version": self.version, "sha256": self.sha256}


@dataclass(frozen=True, slots=True)
class RuntimeProfileMetadata:
    """Verified immutable Python runtime profile metadata and SBOM summary."""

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
    packages: tuple[LockedRuntimePackage, ...]
    manifest_sha256: str
    sbom: Mapping[str, object]

    def package_pins(self) -> tuple[str, ...]:
        """Return ``name==version`` pins for preinstalled package admission."""
        return tuple(f"{pkg.name}=={pkg.version}" for pkg in self.packages)

    def resolved_manifest(self) -> tuple[dict[str, str], ...]:
        """Return the resolved package records recorded on ``code_runs``."""
        return tuple(pkg.to_resolved_record() for pkg in self.packages)


def compute_manifest_sha256(raw: Mapping[str, Any]) -> str:
    """Compute the deterministic canonical SHA-256 digest of a profile manifest."""
    missing = [field for field in CANONICAL_MANIFEST_FIELDS if field not in raw]
    if missing:
        raise RuntimeProfileError(
            f"runtime profile manifest missing required fields: {', '.join(missing)}"
        )
    payload = {field: raw[field] for field in CANONICAL_MANIFEST_FIELDS}
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def verify_runtime_profile_manifest(raw: Mapping[str, Any]) -> RuntimeProfileMetadata:
    """Validate and hash-verify a runtime profile manifest fail-closed."""
    if not isinstance(raw, Mapping):
        raise RuntimeProfileError("runtime profile manifest must be a JSON object")

    declared_digest = raw.get("manifest_sha256")
    if not isinstance(declared_digest, str) or _SHA256_HEX.fullmatch(declared_digest) is None:
        raise RuntimeProfileError("runtime profile manifest has missing or invalid manifest_sha256")

    if compute_manifest_sha256(raw) != declared_digest:
        raise RuntimeProfileError("runtime profile manifest hash mismatch")

    schema_version = raw["schema_version"]
    if schema_version != 1 or isinstance(schema_version, bool):
        raise RuntimeProfileError(f"unsupported runtime profile schema_version: {schema_version!r}")

    profile_id = raw["profile_id"]
    if not isinstance(profile_id, str) or _PROFILE_ID.fullmatch(profile_id) is None:
        raise RuntimeProfileError(f"invalid runtime profile_id: {profile_id!r}")

    raw_aliases = raw["aliases"]
    if not isinstance(raw_aliases, list) or not all(
        isinstance(alias, str) and _PROFILE_ID.fullmatch(alias) is not None for alias in raw_aliases
    ):
        raise RuntimeProfileError("runtime profile aliases must be valid profile identifiers")
    aliases = tuple(raw_aliases)

    base_image = raw["base_image"]
    if not isinstance(base_image, str) or _DIGEST_REF.search(base_image) is None:
        raise RuntimeProfileError("runtime profile base_image must be digest-pinned with @sha256:")

    image_reference = raw["image_reference"]
    if (
        not isinstance(image_reference, str)
        or not image_reference.strip()
        or ":latest" in image_reference
    ):
        raise RuntimeProfileError(
            "runtime profile image_reference must be pinned and never :latest"
        )

    allow_runtime_installs = raw["allow_runtime_installs"]
    duckdb_external_access = raw["duckdb_external_access"]
    if not isinstance(allow_runtime_installs, bool) or not isinstance(duckdb_external_access, bool):
        raise RuntimeProfileError("runtime profile boolean flags must be booleans")
    if duckdb_external_access:
        raise RuntimeProfileError("runtime profile cannot enable DuckDB external access")

    raw_packages = raw["packages"]
    if not isinstance(raw_packages, list) or not raw_packages:
        raise RuntimeProfileError("runtime profile must declare a non-empty locked package closure")

    packages: list[LockedRuntimePackage] = []
    seen_names: set[str] = set()
    for entry in raw_packages:
        if not isinstance(entry, Mapping):
            raise RuntimeProfileError("runtime profile package entry must be an object")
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
            raise RuntimeProfileError("runtime profile package entry is missing required fields")
        assert isinstance(name_raw, str)
        assert isinstance(version_raw, str)
        assert isinstance(filename_raw, str)
        assert isinstance(sha256_raw, str)
        assert isinstance(purl_raw, str)
        canonical = canonicalize_name(name_raw)
        if canonical != name_raw:
            raise RuntimeProfileError(f"package name {name_raw!r} must be PEP-503 canonical")
        if canonical in seen_names:
            raise RuntimeProfileError(f"duplicate package {canonical!r} in runtime profile")
        seen_names.add(canonical)
        try:
            Version(version_raw)
        except InvalidVersion as exc:
            raise RuntimeProfileError(f"invalid package version {version_raw!r}") from exc
        if _SHA256_HEX.fullmatch(sha256_raw) is None:
            raise RuntimeProfileError(f"package {canonical!r} has missing or malformed sha256")
        if not filename_raw.endswith(".whl") or "/" in filename_raw or "\\" in filename_raw:
            raise RuntimeProfileError(
                f"runtime profile artifact {filename_raw!r} must be a binary wheel (.whl)"
            )
        parts = filename_raw[:-4].split("-")
        if len(parts) < 5 or canonicalize_name(parts[0]) != canonical or parts[1] != version_raw:
            raise RuntimeProfileError(
                f"wheel filename {filename_raw!r} does not match {canonical}=={version_raw}"
            )
        if not isinstance(requires_raw, list) or not all(
            isinstance(dep, str) and dep.strip() for dep in requires_raw
        ):
            raise RuntimeProfileError(f"invalid requires list for {canonical!r}")
        packages.append(
            LockedRuntimePackage(
                name=canonical,
                version=version_raw,
                filename=filename_raw,
                sha256=sha256_raw,
                requires=tuple(canonicalize_name(dep) for dep in requires_raw),
                purl=purl_raw,
            )
        )

    for pkg in packages:
        missing_deps = [dep for dep in pkg.requires if dep not in seen_names]
        if missing_deps:
            raise RuntimeProfileError(
                f"runtime profile {profile_id!r} has incomplete closure: missing "
                f"{', '.join(missing_deps)}"
            )

    sbom = raw["sbom"]
    if not isinstance(sbom, Mapping) or sbom.get("component_count") != len(packages):
        raise RuntimeProfileError("runtime profile sbom component_count does not match packages")

    return RuntimeProfileMetadata(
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


class RuntimeProfileCatalog:
    """Verified immutable registry of bundled sandbox Python runtime profiles."""

    def __init__(self, profiles: tuple[RuntimeProfileMetadata, ...]) -> None:
        by_id: dict[str, RuntimeProfileMetadata] = {}
        by_alias: dict[str, RuntimeProfileMetadata] = {}
        for profile in profiles:
            if profile.profile_id in by_id or profile.profile_id in by_alias:
                raise RuntimeProfileError(f"duplicate runtime profile id: {profile.profile_id!r}")
            by_id[profile.profile_id] = profile
            for alias in profile.aliases:
                if alias in by_id or alias in by_alias:
                    raise RuntimeProfileError(f"duplicate runtime profile alias: {alias!r}")
                by_alias[alias] = profile
        self._profiles = profiles
        self._by_id = by_id
        self._by_alias = by_alias

    @classmethod
    def load(cls, directory: Path | None = None) -> RuntimeProfileCatalog:
        target = directory if directory is not None else _MANIFESTS_DIR
        if not target.is_dir():
            raise RuntimeProfileError("sandbox runtime profile manifests directory is unavailable")
        paths = sorted(target.glob("*.json"))
        if not paths:
            raise RuntimeProfileError("no sandbox runtime profile manifests found")
        profiles: list[RuntimeProfileMetadata] = []
        for path in paths:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeProfileError(
                    f"could not read runtime profile manifest {path.name!r}"
                ) from exc
            profiles.append(verify_runtime_profile_manifest(raw))
        return cls(tuple(profiles))

    def resolve(self, profile_id: str) -> RuntimeProfileMetadata:
        key = profile_id.strip().lower()
        found = self._by_id.get(key) or self._by_alias.get(key)
        if found is None:
            raise RuntimeProfileError(f"unknown sandbox runtime profile: {profile_id!r}")
        return found

    def list_profiles(self) -> tuple[RuntimeProfileMetadata, ...]:
        return self._profiles


@lru_cache(maxsize=1)
def get_runtime_profile_catalog() -> RuntimeProfileCatalog:
    """Return the verified singleton catalog of bundled runtime profiles."""
    return RuntimeProfileCatalog.load()


def resolve_runtime_profile(profile_id: str) -> RuntimeProfileMetadata:
    """Resolve and verify a runtime profile id or alias; unknown profiles fail closed."""
    return get_runtime_profile_catalog().resolve(profile_id)


def list_runtime_profiles() -> tuple[RuntimeProfileMetadata, ...]:
    """Return all verified curated runtime profiles."""
    return get_runtime_profile_catalog().list_profiles()


__all__ = [
    "CANONICAL_MANIFEST_FIELDS",
    "LockedRuntimePackage",
    "RuntimeProfileCatalog",
    "RuntimeProfileError",
    "RuntimeProfileMetadata",
    "compute_manifest_sha256",
    "get_runtime_profile_catalog",
    "list_runtime_profiles",
    "resolve_runtime_profile",
    "verify_runtime_profile_manifest",
]
