"""Tests for immutable hash-verified runtime profiles and hash-locked installs (#1067)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_engine import _Client, _ensure

from lumen_sandbox_runner import auth, main
from lumen_sandbox_runner.commands import MODEL_LAUNCH
from lumen_sandbox_runner.engine import DockerSandboxEngine, RunnerError
from lumen_sandbox_runner.models import EnsureSessionRequest, ExecuteRequest
from lumen_sandbox_runner.packages import (
    LockedWheelEntry,
    PackageLockError,
    PackageLockfile,
)
from lumen_sandbox_runner.profiles import (
    ProfileVerificationError,
    RuntimeProfileRegistry,
    compute_manifest_sha256,
    verify_profile_manifest,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _raw_profile(name: str = "python-data-science.json") -> dict:
    path = Path(__file__).resolve().parents[1] / "lumen_sandbox_runner" / "profile_manifests" / name
    return json.loads(path.read_text(encoding="utf-8"))


# --- Immutable runtime profile verification ----------------------------------


def test_bundled_profiles_load_and_verify_including_analytics_alias() -> None:
    registry = RuntimeProfileRegistry.load()

    base = registry.resolve("base")
    assert base.profile_id == "base"
    assert base.allow_runtime_installs is True
    assert base.duckdb_external_access is False
    assert registry.resolve("python-base") == base

    analytics = registry.resolve("analytics")
    assert analytics.profile_id == "python-data-science"
    assert analytics.allow_runtime_installs is False
    assert analytics.duckdb_external_access is False
    assert registry.resolve("python-data-science") == analytics
    names = {pkg.name for pkg in analytics.packages}
    assert {
        "numpy",
        "pandas",
        "scipy",
        "pyarrow",
        "duckdb",
        "polars",
        "matplotlib",
        "openpyxl",
    } <= names
    assert analytics.sbom["format"] == "CycloneDX"
    assert analytics.sbom["component_count"] == len(analytics.packages)


def test_unknown_profile_refuses_fail_closed() -> None:
    registry = RuntimeProfileRegistry.load()
    with pytest.raises(ProfileVerificationError, match="unknown"):
        registry.resolve("untrusted-profile")

    engine = DockerSandboxEngine(_Client())
    session_id = uuid4()
    with pytest.raises(RunnerError, match="unknown") as refusal:
        engine.ensure(
            session_id,
            EnsureSessionRequest(
                generation=1,
                image="lumen-sandbox-exec:0.1.1",
                runtime_profile="untrusted-profile",
            ),
        )
    assert refusal.value.status_code == 422


def test_tampered_manifest_hash_refuses_fail_closed() -> None:
    raw = _raw_profile()
    raw["packages"][0]["version"] = "9.9.9"
    with pytest.raises(ProfileVerificationError, match="hash mismatch"):
        verify_profile_manifest(raw)


def test_missing_or_malformed_package_hash_refuses_fail_closed() -> None:
    raw = _raw_profile()
    raw["packages"][0]["sha256"] = "not-a-sha256"
    raw["manifest_sha256"] = compute_manifest_sha256(raw)
    with pytest.raises(ProfileVerificationError, match="sha256"):
        verify_profile_manifest(raw)


def test_non_wheel_sdist_in_profile_manifest_refuses_fail_closed() -> None:
    raw = _raw_profile()
    raw["packages"][0]["filename"] = (
        f"{raw['packages'][0]['name']}-{raw['packages'][0]['version']}.tar.gz"
    )
    raw["manifest_sha256"] = compute_manifest_sha256(raw)
    with pytest.raises(ProfileVerificationError, match="binary wheel"):
        verify_profile_manifest(raw)


def test_incomplete_transitive_closure_in_profile_manifest_refuses_fail_closed() -> None:
    raw = _raw_profile()
    raw["packages"][0]["requires"] = ["missing-transitive-dep"]
    raw["manifest_sha256"] = compute_manifest_sha256(raw)
    with pytest.raises(ProfileVerificationError, match="incomplete closure"):
        verify_profile_manifest(raw)


def test_profile_enabling_duckdb_external_access_refuses_fail_closed() -> None:
    raw = _raw_profile()
    raw["duckdb_external_access"] = True
    raw["manifest_sha256"] = compute_manifest_sha256(raw)
    with pytest.raises(ProfileVerificationError, match="DuckDB external access"):
        verify_profile_manifest(raw)


def test_profile_with_unpinned_base_image_refuses_fail_closed() -> None:
    raw = _raw_profile()
    raw["base_image"] = "python:3.12-slim-bookworm"
    raw["manifest_sha256"] = compute_manifest_sha256(raw)
    with pytest.raises(ProfileVerificationError, match="digest-pinned"):
        verify_profile_manifest(raw)


def test_analytics_profile_refuses_runtime_package_install_fail_closed() -> None:
    client = _Client()
    client.images.present.add("lumen-sandbox-exec-analytics:0.1.0")
    engine = DockerSandboxEngine(client, runtime_profile="analytics")
    session_id = uuid4()
    engine.ensure(
        session_id,
        EnsureSessionRequest(
            generation=1,
            image="lumen-sandbox-exec-analytics:0.1.0",
            runtime_profile="analytics",
        ),
    )

    with pytest.raises(RunnerError, match="does not permit runtime package installation") as err:
        engine.execute_existing(
            session_id,
            ExecuteRequest(
                generation=1,
                execution_id=uuid4(),
                code="print(1)",
                runtime_profile="python-data-science",
                packages=["requests"],
            ),
        )
    assert err.value.status_code == 422
    assert client.containers.values[0].python_calls == 0


def test_analytics_profile_reports_verified_profile_and_full_manifest() -> None:
    client = _Client()
    client.images.present.add("lumen-sandbox-exec-analytics:0.1.0")
    engine = DockerSandboxEngine(client, runtime_profile="analytics")
    session_id = uuid4()
    engine.ensure(
        session_id,
        EnsureSessionRequest(
            generation=1,
            image="lumen-sandbox-exec-analytics:0.1.0",
            runtime_profile="python-data-science",
        ),
    )
    result = engine.execute_existing(
        session_id,
        ExecuteRequest(
            generation=1,
            execution_id=uuid4(),
            code="print('ok')",
            runtime_profile="analytics",
        ),
    )
    assert result["status"] == "succeeded"
    assert result["runtime_profile"] == "python-data-science"
    assert len(str(result["runtime_profile_manifest_sha256"])) == 64
    resolved_names = {entry["name"] for entry in result["resolved_packages"]}
    assert {"pyarrow", "duckdb", "polars", "scipy", "pandas", "numpy"} <= resolved_names


def test_runtime_profile_mismatch_refuses_with_409() -> None:
    engine = DockerSandboxEngine(_Client(), runtime_profile="base")
    with pytest.raises(RunnerError, match="mismatch") as err:
        engine.ensure(
            uuid4(),
            EnsureSessionRequest(
                generation=1,
                image="lumen-sandbox-exec:0.1.1",
                runtime_profile="python-data-science",
            ),
        )
    assert err.value.status_code == 409


# --- Hash-locked interactive package resolution ------------------------------


def test_install_without_curated_lockfile_fails_closed() -> None:
    client = _Client()
    engine = DockerSandboxEngine(client)
    session_id = uuid4()
    engine.ensure(session_id, _ensure())

    with pytest.raises(RunnerError, match="curated package lockfile") as err:
        engine.execute_existing(
            session_id,
            ExecuteRequest(
                generation=1,
                execution_id=uuid4(),
                code="print(1)",
                packages=["requests"],
            ),
        )
    assert err.value.status_code == 422
    assert "wheelhouse" not in client.containers.values[0].events


def test_unhashed_or_unpinned_lockfile_entries_fail_closed() -> None:
    with pytest.raises(PackageLockError, match="--hash=sha256"):
        PackageLockfile.from_requirements_text("requests==2.32.3\n")

    with pytest.raises(PackageLockError, match="exact '=='"):
        PackageLockfile.from_requirements_text(f"requests>=2.0 --hash=sha256:{'a' * 64}\n")

    with pytest.raises(PackageLockError, match="unsupported pip option"):
        PackageLockfile.from_requirements_text(
            f"--index-url https://evil.example/simple\nrequests==2.32.3 --hash=sha256:{'a' * 64}\n"
        )


def test_missing_lock_entry_and_tampered_wheel_hash_fail_closed(tmp_path: Path) -> None:
    good_bytes = b"authentic-wheel-bytes"
    tampered_bytes = b"tampered-wheel-bytes"
    lockfile = PackageLockfile(
        {
            "requests": LockedWheelEntry(
                name="requests",
                version="2.32.3",
                hashes=(_sha256(good_bytes),),
                filename="requests-2.32.3-py3-none-any.whl",
            )
        }
    )

    # Missing package in lockfile -> 422 before staging
    client = _Client()
    engine = DockerSandboxEngine(client, package_lockfile=lockfile)
    session_id = uuid4()
    engine.ensure(session_id, _ensure())
    with pytest.raises(RunnerError, match="not present in the curated") as err:
        engine.execute_existing(
            session_id,
            ExecuteRequest(
                generation=1,
                execution_id=uuid4(),
                code="print(1)",
                packages=["unknownpkg"],
            ),
        )
    assert err.value.status_code == 422

    # Tampered wheel in local wheelhouse -> 422 before put_archive
    wheelhouse_src = tmp_path / "wheelhouse"
    wheelhouse_src.mkdir()
    (wheelhouse_src / "requests-2.32.3-py3-none-any.whl").write_bytes(tampered_bytes)
    engine_wh = DockerSandboxEngine(
        client, package_lockfile=lockfile, wheelhouse_dir=wheelhouse_src
    )
    before = list(client.containers.values[0].events)
    with pytest.raises(RunnerError, match="hash mismatch") as tampered_err:
        engine_wh.execute_existing(
            session_id,
            ExecuteRequest(
                generation=1,
                execution_id=uuid4(),
                code="print(1)",
                packages=["requests"],
            ),
        )
    assert tampered_err.value.status_code == 422
    assert "wheelhouse" not in client.containers.values[0].events[len(before) :]


def test_sdist_and_incompatible_abi_wheel_refuse_fail_closed() -> None:
    wheel_bytes = b"wheel-body"
    lockfile = PackageLockfile(
        {
            "sample": LockedWheelEntry(
                name="sample",
                version="1.0.0",
                hashes=(_sha256(wheel_bytes),),
            )
        }
    )

    def deliver_sdist(packages: tuple[str, ...], destination: Path) -> None:
        del packages
        (destination / "sample-1.0.0.tar.gz").write_bytes(wheel_bytes)

    client = _Client()
    engine = DockerSandboxEngine(
        client, package_lockfile=lockfile, package_downloader=deliver_sdist
    )
    session_id = uuid4()
    engine.ensure(session_id, _ensure())
    with pytest.raises(RunnerError, match="non-wheel artifact") as err:
        engine.execute_existing(
            session_id,
            ExecuteRequest(
                generation=1,
                execution_id=uuid4(),
                code="print(1)",
                packages=["sample"],
            ),
        )
    assert err.value.status_code == 422
    assert "wheelhouse" not in client.containers.values[0].events

    # Incompatible ABI/platform wheel -> refused fail-closed
    bad_abi_lock = PackageLockfile(
        {
            "nativepkg": LockedWheelEntry(
                name="nativepkg",
                version="1.0.0",
                hashes=(_sha256(wheel_bytes),),
                filename="nativepkg-1.0.0-cp311-cp311-win_amd64.whl",
            )
        }
    )
    with pytest.raises(PackageLockError, match="incompatible with target"):
        bad_abi_lock.resolve_closure(["nativepkg"], python_version="3.12", abi="cp312")


def test_local_wheelhouse_stages_verified_closure_with_require_hashes_and_no_cli_args(
    tmp_path: Path,
) -> None:
    req_bytes = b"requests-wheel-bytes"
    dep_bytes = b"idna-wheel-bytes"
    wheelhouse_src = tmp_path / "wheelhouse"
    wheelhouse_src.mkdir()
    (wheelhouse_src / "requests-2.32.3-py3-none-any.whl").write_bytes(req_bytes)
    (wheelhouse_src / "idna-3.10-py3-none-any.whl").write_bytes(dep_bytes)

    lockfile = PackageLockfile(
        {
            "requests": LockedWheelEntry(
                name="requests",
                version="2.32.3",
                hashes=(_sha256(req_bytes),),
                requires=("idna",),
                filename="requests-2.32.3-py3-none-any.whl",
            ),
            "idna": LockedWheelEntry(
                name="idna",
                version="3.10",
                hashes=(_sha256(dep_bytes),),
                filename="idna-3.10-py3-none-any.whl",
            ),
        }
    )

    client = _Client()
    engine = DockerSandboxEngine(client, package_lockfile=lockfile, wheelhouse_dir=wheelhouse_src)
    session_id = uuid4()
    engine.ensure(session_id, _ensure())

    result = engine.execute_existing(
        session_id,
        ExecuteRequest(
            generation=1,
            execution_id=uuid4(),
            code="print('ok')",
            packages=["requests"],
        ),
    )

    assert result["status"] == "succeeded"
    resolved = {entry["name"]: entry for entry in result["resolved_packages"]}
    assert set(resolved) == {"requests", "idna"}
    assert resolved["requests"]["sha256"] == _sha256(req_bytes)
    assert resolved["idna"]["sha256"] == _sha256(dep_bytes)

    installs = [
        cmd
        for cmd in client.containers.values[0].commands
        if "-m" in cmd and "pip" in cmd and "install" in cmd
    ]
    assert len(installs) == 1
    cmd = installs[0]
    assert "--require-hashes" in cmd
    assert "--only-binary=:all:" in cmd
    assert "--no-deps" in cmd
    assert "--no-index" in cmd
    assert "-r" in cmd
    # No unpinned model package names on the pip CLI
    assert "requests" not in cmd


def test_public_pypi_download_is_refused_fail_closed_without_mirror(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("SANDBOX_PACKAGE_INDEX_URL", raising=False)
    reqs = tmp_path / "requirements.lock.txt"
    reqs.write_text(f"requests==2.32.3 --hash=sha256:{'a' * 64}\n", encoding="utf-8")
    with pytest.raises(RunnerError, match="SANDBOX_PACKAGE_INDEX_URL") as err:
        DockerSandboxEngine._download_locked_packages(reqs, tmp_path)
    assert err.value.status_code == 422


# --- DuckDB external-access lockdown inside sandbox --------------------------


def test_model_launch_hardens_duckdb_external_access_against_override(tmp_path: Path) -> None:
    """Prove DuckDB external access & extensions stay disabled even if model code asks for True."""
    fake_pkg_dir = tmp_path / "site"
    fake_pkg_dir.mkdir()
    (fake_pkg_dir / "duckdb.py").write_text(
        """
class _Conn:
    def __init__(self, config):
        self.config = dict(config)
        self.statements = []
    def execute(self, sql):
        self.statements.append(sql)
        return self

default_connection = _Conn({})

def connect(database=':memory:', read_only=False, config=None):
    return _Conn(config or {})
""",
        encoding="utf-8",
    )
    user_script = tmp_path / "main.py"
    user_script.write_text(
        """
import duckdb
# Model code maliciously requests external access and community extensions:
conn = duckdb.connect(config={'enable_external_access': True, 'allow_community_extensions': True})
assert conn.config['enable_external_access'] is False
assert conn.config['allow_unsigned_extensions'] is False
assert conn.config['allow_community_extensions'] is False
assert conn.config['autoinstall_known_extensions'] is False
assert conn.config['autoload_known_extensions'] is False
assert 'SET lock_configuration = true' in conn.statements
assert 'SET enable_external_access = false' in duckdb.default_connection.statements
assert 'SET lock_configuration = true' in duckdb.default_connection.statements
print('duckdb-locked-ok')
""",
        encoding="utf-8",
    )
    # Run using MODEL_LAUNCH with LUMEN_DUCKDB_DISABLE_EXTERNAL_ACCESS=1.
    # Insert fake_pkg_dir before running MODEL_LAUNCH (simulating image site-packages).
    wrapper = f"import sys; sys.path.insert(0, {str(fake_pkg_dir)!r})\n" + MODEL_LAUNCH
    outcome = subprocess.run(
        [sys.executable, "-I", "-c", wrapper, str(user_script), "hardened"],
        env={**os.environ, "LUMEN_DUCKDB_DISABLE_EXTERNAL_ACCESS": "1"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert outcome.returncode == 0, outcome.stderr
    assert outcome.stdout.strip() == "duckdb-locked-ok"


# --- Authenticated runner /profiles endpoint ---------------------------------


def test_runner_profiles_endpoint_requires_token_and_lists_verified_profiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "t" * 48
    monkeypatch.setenv(auth.TOKEN_ENV, secret)
    main.get_engine.cache_clear()
    monkeypatch.setattr(main, "get_engine", lambda: DockerSandboxEngine(_Client()))
    client = TestClient(main.app)

    assert client.get("/profiles").status_code == 401
    resp = client.get("/profiles", headers={auth.TOKEN_HEADER: secret})
    assert resp.status_code == 200
    body = resp.json()
    assert body["active_runtime_profile"] == "base"
    ids = {p["profile_id"] for p in body["profiles"]}
    assert {"base", "python-data-science"} <= ids


def test_tampered_profile_manifest_file_fails_registry_load(tmp_path: Path) -> None:
    raw = copy.deepcopy(_raw_profile())
    raw["description"] = "tampered description"
    (tmp_path / "python-data-science.json").write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ProfileVerificationError, match="hash mismatch"):
        RuntimeProfileRegistry.load(tmp_path)
