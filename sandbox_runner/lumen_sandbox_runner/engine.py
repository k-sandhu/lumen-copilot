"""Docker implementation of reusable offline root containers (ADR-0020)."""

from __future__ import annotations

import base64
import codecs
import contextlib
import hashlib
import io
import json
import mimetypes
import os
import re
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID

from docker.errors import NotFound
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from lumen_sandbox_runner.binary import (
    CHUNK,
    MAX_LEGACY_BYTES,
    OutputFile,
    Transfer,
    relative_input_path,
)
from lumen_sandbox_runner.commands import (
    MODEL_LAUNCH,
    PACKAGE_REPLACE,
    PROCESS_CLEANUP,
    PROCESS_SNAPSHOT,
)
from lumen_sandbox_runner.execution import ExecutionDeadline, check_deadline, current_deadline
from lumen_sandbox_runner.hardened import (
    HARDENED_IDLE_COMMAND,
    HARDENED_INPUTS_CHECK,
    HARDENED_LABEL,
    HARDENED_UID,
    HARDENED_USER,
    HARDENED_WORKSPACE_CHECK,
    HardenedProfile,
    HardenedProfileError,
    curated_environment,
)
from lumen_sandbox_runner.models import ContainerPolicy, EnsureSessionRequest, ExecuteRequest
from lumen_sandbox_runner.packages import (
    PackageLockError,
    PackageLockfile,
    stage_wheels_from_local_wheelhouse,
)
from lumen_sandbox_runner.profiles import (
    ProfileVerificationError,
    RuntimeProfileManifest,
    RuntimeProfileRegistry,
)

_MANAGED_LABEL = "com.lumen.sandbox.managed"
_SESSION_LABEL = "com.lumen.sandbox.session"
_GENERATION_LABEL = "com.lumen.sandbox.generation"
_ANALYTICAL_LABEL = "com.lumen.sandbox.analytical-execution"
# Stable idle tree: periodic replacement sleeps would be mistaken for execution
# descendants when a deployment permits an execution longer than an hour.
_IDLE_COMMAND = ["sleep", "infinity"]

#: The OCI runtimes this runner will launch: the hardened Docker baseline, or gVisor.
_KNOWN_RUNTIMES = ("runc", "runsc")

_WORKSPACE = "/workspace"
_HARDENED_WORKDIR = f"{_WORKSPACE}/work"
_HARDENED_INPUTS = f"{_WORKSPACE}/inputs"
_STAGING_DIRECTORY = "/lumen-inputs"
_HARDENED_STAGED_BYTES_CAP = 16 * 1024 * 1024
_HARDENED_STAGED_FILES_CAP = 64
_HARDENED_ENV = {
    "HOME": f"{_HARDENED_WORKDIR}/.home",
    "TMPDIR": f"{_HARDENED_WORKDIR}/.tmp",
    "MPLCONFIGDIR": f"{_HARDENED_WORKDIR}/.tmp/matplotlib",
    "MPLBACKEND": "Agg",
    "LANG": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
    "LUMEN_DUCKDB_DISABLE_EXTERNAL_ACCESS": "1",
}


def _workspace_volume(scratch_bytes: int, *, hardened: bool = False) -> dict[str, Any]:
    """The bounded session workspace: an anonymous volume backed by a sized tmpfs.

    Never a ``tmpfs`` mount (#838). Docker's archive API — ``put_archive`` for code
    and inputs, ``get_archive`` for outputs, i.e. ``docker cp`` — cannot see a tmpfs
    mount, so every bounded execution failed with "Could not find the file". A
    local-driver volume with tmpfs options keeps the same size bound and memory
    accounting, is reachable by the archive API under a read-only rootfs, and is
    deleted with its container (``remove(v=True)``). ``NoCopy`` keeps it empty, as a
    fresh tmpfs was.
    """
    return {
        "Target": _WORKSPACE,
        "Type": "volume",
        "VolumeOptions": {
            "NoCopy": True,
            "DriverConfig": {
                "Name": "local",
                "Options": {
                    "type": "tmpfs",
                    "device": "tmpfs",
                    "o": f"size={scratch_bytes},nosuid,nodev"
                    + (",noexec,mode=0755" if hardened else ""),
                },
            },
        },
    }


def _input_mount(name: str, *, readonly: bool) -> dict[str, object]:
    return {
        "Target": _HARDENED_INPUTS if readonly else _STAGING_DIRECTORY,
        "Type": "volume",
        "Source": name,
        "ReadOnly": readonly,
        "VolumeOptions": {"NoCopy": True},
    }


#: Hard ceiling on how many bytes of ONE execution's output directory this process
#: will read into memory, whatever a caller asks for. ``get_archive`` streams a tar of
#: a MODEL-CONTROLLED directory: without a budget, one ``open('big','wb').write(...)``
#: in a chat turn takes the only Docker-socket holder past its container memory limit,
#: and the OOM killer removes code execution for every tenant. A session may request
#: LESS (the backend sends ``SANDBOX_OUTPUT_BYTES_CAP``); nothing may request more.
_OUTPUT_BYTES_CEILING = 64 * 1024 * 1024
#: Hard ceiling on collected output FILES per execution. The byte budget alone does
#: not bound this: a tar member costs ~1 KiB on the wire, so 32 MiB admits ~32k
#: members, and each one becomes an object-store PUT + an artifacts row + an audit
#: event in the caller's transaction. Generous for a chat turn, fatal as a fan-out.
_MAX_OUTPUT_MEMBERS = 64
_MAX_ARCHIVE_ENTRIES = 256
_MAX_ANALYTICAL_OPERATIONS = 64

#: Cap on the stdout/stderr this process retains per execution — and, since #519,
#: on what it ever HOLDS. Model-code execs stream through the low-level API and drop
#: everything past this as chunks arrive, so ``print('x'*2_000_000_000)`` costs the
#: cap plus one chunk instead of two gigabytes inside the Docker-socket holder. The
#: comment that used to sit here admitted the opposite; ADR-0013 §G7 records the
#: change.
_MAX_STREAM_CHARS = 256 * 1024

#: How often, and how far apart, a finished exec stream's exit status is re-read
#: before it is declared indeterminate (#561). About a second in total: long enough
#: for the daemon's `Running=True`/`ExitCode=None` window around exit, short enough
#: that a process which closed its pipes and kept running is not waited on — it is
#: killed by the execution's process cleanup and the run fails closed.
_EXIT_CODE_INSPECTIONS = 10
_EXIT_CODE_RETRY_SECONDS = 0.1

#: How many completed execution results are retained for idempotent re-reads. The
#: cache is keyed per (session, generation, execution) and was previously unbounded,
#: so long-lived sessions accumulated every result — up to the output cap each —
#: until close. Oldest-first eviction keeps it bounded; an evicted key simply
#: re-executes rather than returning a stale answer.
_MAX_CACHED_RESULTS = 64

#: …and a byte ceiling on the same cache, because the entry count alone does not bound
#: it (#554 review). Each retained result carries its collected output as base64 — up to
#: ~4/3 of the output cap, which defaults to 32 MiB — so 64 entries is ~2.7 GiB against
#: the runner's 1 GiB compose limit. One user looping ~23 max-output executions in a
#: single chat OOMs the Docker-socket holder and takes code execution down for every
#: tenant. Sequential, no concurrency needed, and the #519 collection permit does
#: nothing against it: that bounds what is IN FLIGHT, this bounds what the process goes
#: on HOLDING.
#:
#: 128 MiB is comfortably above one max-size result (so idempotent re-reads still work
#: for the case they exist for) and comfortably below the container limit.
_MAX_CACHED_RESULT_BYTES = 128 * 1024 * 1024

#: How many collections may run AT ONCE in this process (#519 part 2).
#:
#: Every bound above is per-EXECUTION. Locks are per-session, so executions in
#: different sessions collect concurrently, and one max-size collection peaks at
#: roughly 4x its byte budget (the raw member, the accumulated base64, the JSON
#: string, and its encoded bytes) — ~256 MiB against the runner's 1 GiB compose
#: limit. Three or four concurrent tenants at the ceiling therefore OOM the Docker
#: socket holder: exactly the failure the per-execution budget was added to prevent,
#: just reached from a different direction.
#:
#: A permit makes the process-wide peak a DECLARED number rather than an emergent one:
#: at most this many collections are in flight, so peak collection memory is bounded
#: by permits x per-execution peak regardless of how many tenants are running. Waiting
#: for a permit costs latency on a turn that has already finished computing; running
#: out of memory costs every tenant on the host.
_MAX_CONCURRENT_COLLECTIONS = 3

#: Process-wide, deliberately module-level: the engine is `lru_cache`d to one
#: instance, but the bound must hold even if that ever changes — it is a property of
#: the process's memory, not of an engine object.
_collection_permits = threading.BoundedSemaphore(_MAX_CONCURRENT_COLLECTIONS)

#: The effective budget rides on the container, so an execution against an
#: already-ensured generation enforces the number that generation was created with.
_OUTPUT_CAP_LABEL = "com.lumen.sandbox.output-cap"

#: Fingerprint of the resource bounds a container was created with (#589).
#: Reusing a container whose bounds differ from the ones now requested
#: would silently run under stale limits, so a mismatch recreates it —
#: the same treatment a runtime mismatch already gets.
_BOUNDS_LABEL = "com.lumen.sandbox.bounds"
_WALL_CLOCK_LABEL = "com.lumen.sandbox.wall-clock"

#: A PEP-503 distribution name and nothing else. Asserted on the parsed name of every
#: requirement before it reaches a pip argv. It is defence in depth, deliberately: a
#: leading dash cannot survive ``Requirement()`` (PEP-508 requires a letter or digit
#: first), and the backend's admission layer parses the same string before this one
#: ever sees it. Both of those reject only what they are handed; this asserts the
#: property the argv actually depends on, so a future ``packaging`` relaxation cannot
#: quietly turn a "package name" into a pip option.
_DISTRIBUTION_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

#: The end-of-options separator. Everything after it is a positional argument, so pip
#: reads it as a requirement even if it is spelled like a flag (verified against the
#: shipped pip: ``pip download -- --index-url=…`` reports an *invalid requirement*,
#: while the same argv without the separator consumes it as an option).
_END_OF_OPTIONS = "--"

#: Where wheels are fetched from (#509). ADR-0013 §3 conditions install-based package
#: expansion on "an admin-allowlisted, hash-pinned internal mirror"; leaving the index
#: implicit meant an allow-list grant trusted whatever the public PyPI served at that
#: moment, with no way for a deploy to point elsewhere without patching code. Unset
#: keeps pip's default (public PyPI) so nothing changes for an existing deploy — and
#: the honesty note below still applies to that case.
_INDEX_URL_ENV = "SANDBOX_PACKAGE_INDEX_URL"
_LOCKFILE_ENV = "SANDBOX_PACKAGE_LOCKFILE"
_WHEELHOUSE_DIR_ENV = "SANDBOX_WHEELHOUSE_DIR"
_RUNTIME_PROFILE_ENV = "SANDBOX_RUNTIME_PROFILE"


def _wheel_distribution(filename: str) -> str:
    """The distribution name encoded in a wheel filename (PEP 427).

    ``{distribution}-{version}(-{build})?-{python}-{abi}-{platform}.whl`` — so the
    name is everything before the first hyphen, with PEP 503 canonicalisation applied
    so ``Foo_Bar`` and ``foo-bar`` compare equal. Reading the FILENAME rather than the
    wheel metadata is deliberate: the filename is what pip resolves and installs by,
    it needs no unzip, and a mismatch between the two would be its own problem.
    """
    stem = filename[:-4] if filename.endswith(".whl") else filename
    name = stem.split("-", 1)[0]
    return canonicalize_name(name)


def _result_size(result: dict[str, object]) -> int:
    """Roughly how much memory a cached result retains (#554 review).

    Dominated by the base64 of collected output files; stdout/stderr are already capped
    at ``_MAX_STREAM_CHARS`` each but are counted anyway so the estimate never runs
    under. Approximate on purpose — this drives eviction, not accounting, and walking
    the structure precisely on every execution would cost more than it saves.
    """
    total = len(str(result.get("stdout", ""))) + len(str(result.get("stderr", "")))
    files = result.get("output_files")
    if isinstance(files, list):
        for entry in files:
            if isinstance(entry, dict):
                total += len(str(entry.get("data_b64", "")))
    return total


class RunnerError(RuntimeError):
    """Safe internal-runner failure carrying an HTTP status."""

    def __init__(self, message: str, *, status_code: int = 500) -> None:
        self.status_code = status_code
        super().__init__(message)


class _BudgetedReader:
    """A read-only file view over a chunk stream that stops at a hard byte budget.

    ``tarfile`` in stream mode (``r|*``) only ever calls ``read``, so this is the whole
    interface it needs. Once the budget is spent the reader reports EOF instead of
    pulling more of a model-controlled archive into memory; ``exhausted`` records that
    data was actually dropped (a stream that ends exactly on the budget is not
    truncated). Peak memory is the budget plus at most one source chunk.
    """

    def __init__(self, chunks: Iterable[bytes], budget: int) -> None:
        self._chunks = iter(chunks)
        self._buffer = bytearray()
        self._remaining = max(budget, 0)
        self.exhausted = False

    def read(self, size: int = -1) -> bytes:
        # Once the budget is spent, stop pulling from the source stream altogether:
        # draining the rest of a huge archive costs nothing in memory but keeps the
        # daemon streaming it. Buffered bytes are still served, then EOF.
        while not self.exhausted and (size < 0 or len(self._buffer) < size):
            try:
                check_deadline()
                chunk = next(self._chunks)
            except StopIteration:
                break
            if not chunk:
                continue
            if len(chunk) > self._remaining:
                # Keep only what the budget still allows, then stop reading entirely.
                self.exhausted = True
                if self._remaining > 0:
                    self._buffer.extend(chunk[: self._remaining])
                    self._remaining = 0
                break
            self._remaining -= len(chunk)
            self._buffer.extend(chunk)
        if size < 0:
            size = len(self._buffer)
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data


class SessionLocks:
    """Stable per-session mutexes; executions in one environment never overlap."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[UUID, threading.RLock] = {}

    def get(self, session_id: UUID) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(session_id, threading.RLock())


@dataclass(slots=True)
class _AnalyticalOperation:
    deadline: ExecutionDeadline
    stopping: bool = False
    finished: bool = False
    creating: str | None = None
    unconfirmed: set[str] = field(default_factory=set)
    removed_during_create: set[str] = field(default_factory=set)


class DockerSandboxEngine:
    """The only code that holds and uses the Docker socket."""

    def __init__(
        self,
        client: Any | None = None,
        *,
        package_downloader: Callable[[tuple[str, ...], Path], None] | None = None,
        runtime: str | None = None,
        profile_registry: RuntimeProfileRegistry | None = None,
        runtime_profile: str | None = None,
        package_lockfile: PackageLockfile | Path | None = None,
        wheelhouse_dir: Path | None = None,
    ) -> None:
        self._profile = os.getenv("SANDBOX_PROFILE", "compatibility").strip()
        self._runtime = self._configured_runtime(runtime)
        if self._profile not in {"compatibility", "hardened"}:
            raise RunnerError("invalid sandbox runner profile", status_code=503)
        try:
            self._profiles = (
                profile_registry if profile_registry is not None else RuntimeProfileRegistry.load()
            )
            configured_runtime_profile = (
                runtime_profile
                if runtime_profile is not None
                else os.getenv(_RUNTIME_PROFILE_ENV, "base").strip() or "base"
            )
            self._runtime_profile = self._profiles.resolve(configured_runtime_profile)
        except ProfileVerificationError as exc:
            raise RunnerError(str(exc), status_code=503) from exc
        self._package_lockfile = self._load_package_lockfile(package_lockfile)
        configured_wheelhouse = (
            wheelhouse_dir
            if wheelhouse_dir is not None
            else (Path(raw_wh) if (raw_wh := os.getenv(_WHEELHOUSE_DIR_ENV, "").strip()) else None)
        )
        self._wheelhouse_dir = configured_wheelhouse
        self._hardened: HardenedProfile | None = None
        if self._profile == "hardened":
            if self._runtime != "runsc":
                raise RunnerError("hardened sandbox requires runsc", status_code=503)
            try:
                self._hardened = HardenedProfile.configured()
                self._client = client if client is not None else self._hardened.docker_client()
            except HardenedProfileError as exc:
                raise RunnerError(str(exc), status_code=503) from exc
        else:
            self._client = client if client is not None else self._docker_client()
        self._locks = SessionLocks()
        self._custom_downloader = package_downloader
        self._download = package_downloader or self._download_binary_packages
        self._results: dict[tuple[UUID, int, UUID], dict[str, object]] = {}
        self._analytical_lock = threading.Lock()
        self._analytical_active: dict[tuple[UUID, int], _AnalyticalOperation] = {}
        self._analytical_closing: dict[tuple[UUID, int | None], int] = {}
        #: Retained bytes per cached key, so eviction can bound memory
        #: rather than only entry count.
        self._result_bytes: dict[tuple[UUID, int, UUID], int] = {}

    @staticmethod
    def _load_package_lockfile(
        explicit: PackageLockfile | Path | None,
    ) -> PackageLockfile | None:
        if isinstance(explicit, PackageLockfile):
            return explicit
        path = explicit
        if path is None:
            raw = os.getenv(_LOCKFILE_ENV, "").strip()
            if not raw:
                return None
            path = Path(raw)
        try:
            return PackageLockfile.from_file(path)
        except PackageLockError as exc:
            raise RunnerError(str(exc), status_code=503) from exc

    def list_profiles(self) -> dict[str, object]:
        """Return verified immutable runtime profiles and active runner posture."""
        return {
            "sandbox_profile": self._profile,
            "active_runtime_profile": self._runtime_profile.profile_id,
            "active_manifest_sha256": self._runtime_profile.manifest_sha256,
            "profiles": [profile.to_summary() for profile in self._profiles.list_profiles()],
        }

    def verify_profile(self, profile_id: str) -> RuntimeProfileManifest:
        """Resolve and verify a runtime profile id or alias, failing closed."""
        try:
            resolved = self._profiles.resolve(profile_id)
        except ProfileVerificationError as exc:
            raise RunnerError(str(exc), status_code=422) from exc
        if resolved.profile_id != self._runtime_profile.profile_id:
            raise RunnerError(
                f"sandbox runtime profile mismatch: runner is configured for "
                f"{self._runtime_profile.profile_id!r} but request asked for "
                f"{resolved.profile_id!r}",
                status_code=409,
            )
        return resolved

    def _resolve_request_runtime_profile(self, requested: str | None) -> RuntimeProfileManifest:
        if requested is None:
            return self._runtime_profile
        return self.verify_profile(requested)

    @staticmethod
    def _docker_client() -> Any:
        from lumen_sandbox_runner.transport import DeadlineDockerClient

        return DeadlineDockerClient.from_env()

    def ready(self) -> dict[str, str]:
        if self._hardened is not None:
            self._hardened_image_id()
        else:
            try:
                if not self._client.ping():
                    raise ValueError("daemon not responding")
            except Exception as exc:
                raise RunnerError("sandbox daemon unavailable", status_code=503) from exc
        return {"status": "ready", "profile": self._profile}

    def _hardened_image_id(self) -> str:
        assert self._hardened is not None
        try:
            self._hardened.require_daemon(self._client)
            return self._hardened.require_image(self._client)
        except HardenedProfileError as exc:
            raise RunnerError(str(exc), status_code=503) from exc

    def recover_hardened_sessions(self) -> int:
        if self._hardened is None:
            return 0
        # A single runner owns this dedicated daemon. Discard its previous
        # workspaces before accepting any execution after a restart.
        try:
            self._hardened.require_host(self._client)
            containers = self._client.containers.list(
                all=True,
                filters={
                    "label": [
                        f"{_MANAGED_LABEL}=true",
                        f"{HARDENED_LABEL}={self._hardened.daemon_id}",
                    ]
                },
            )
            for container in containers:
                self._remove(container)
            self._remove_analytical_volumes()
            return len(containers)
        except HardenedProfileError as exc:
            raise RunnerError(str(exc), status_code=503) from exc
        except RunnerError:
            raise
        except Exception as exc:
            raise RunnerError("hardened sandbox recovery unavailable", status_code=503) from exc

    def _require_profile(self, requested: str) -> None:
        if requested != self._profile:
            raise RunnerError("sandbox runner profile does not match the request", status_code=409)

    def _require_hardened_bounds(self, policy: ContainerPolicy | None) -> ContainerPolicy:
        if policy is None or any(
            value is None
            for value in (
                policy.cpus,
                policy.memory_bytes,
                policy.pids_limit,
                policy.scratch_bytes,
                policy.wall_clock_seconds,
                policy.output_bytes_cap,
            )
        ):
            raise RunnerError("hardened sandbox requires all runtime bounds", status_code=422)
        self._require_agreed_runtime(policy.runtime)
        return policy

    def _check_hardened_execution(self, container: Any, request: ExecuteRequest) -> None:
        if self._hardened is None:
            return
        if request.packages:
            raise RunnerError("hardened sandbox does not install packages", status_code=422)
        policy = self._require_hardened_bounds(request.container)
        image_id = self._hardened_image_id()
        container.reload()
        if not self._matches_hardened(container, policy, image_id):
            self._remove(container)
            raise RunnerError("hardened sandbox container controls unavailable", status_code=503)

    @staticmethod
    def _clip(text: str) -> str:
        """Bound one stream's retained text, saying so in-band when it is cut."""
        if len(text) <= _MAX_STREAM_CHARS:
            return text
        return text[:_MAX_STREAM_CHARS] + (
            f"\n[output truncated at {_MAX_STREAM_CHARS} characters]"
        )

    def _remember(self, key: tuple[UUID, int, UUID], result: dict[str, object]) -> None:
        """Cache a completed result, evicting oldest-first past BOTH bounds.

        Count alone was not a bound on memory: a result retains its collected output as
        base64, so 64 of them can exceed the runner's container limit several times over
        and OOM the Docker-socket holder — see ``_MAX_CACHED_RESULT_BYTES``. Evicting on
        retained bytes as well makes the cache's footprint a declared number.

        An evicted key simply re-executes rather than returning a stale answer, so
        eviction costs work, never correctness.
        """
        self._results[key] = result
        self._result_bytes[key] = _result_size(result)
        while self._results and (
            len(self._results) > _MAX_CACHED_RESULTS
            or sum(self._result_bytes.values()) > _MAX_CACHED_RESULT_BYTES
        ):
            oldest = next(iter(self._results))
            self._results.pop(oldest, None)
            self._result_bytes.pop(oldest, None)

    @staticmethod
    def _container_runtime(container: Any) -> str | None:
        """The runtime a container is ACTUALLY running under, or ``None`` if unreadable.

        Read from ``HostConfig.Runtime`` on the live inspect payload (``reload()`` has
        just refreshed it). ``None`` means the daemon did not report one — treated as
        "cannot prove a mismatch", so an unreadable value never destroys a working
        session; the launch-time checks still govern anything newly created.
        """
        attrs = getattr(container, "attrs", None)
        if not isinstance(attrs, dict):
            return None
        host_config = attrs.get("HostConfig")
        if not isinstance(host_config, dict):
            return None
        runtime = host_config.get("Runtime")
        return runtime if isinstance(runtime, str) and runtime else None

    @staticmethod
    def _configured_runtime(explicit: str | None) -> str:
        """Resolve the OCI runtime from THIS SERVICE's configuration, never a request.

        ``EnsureSessionRequest`` still carries ``runtime`` (the backend sends its own
        ``SANDBOX_RUNTIME`` and older payloads must keep validating), but a
        caller-selectable runtime means a deploy whose entire safety argument rests on
        gVisor can be downgraded to ``runc`` for one session by whoever can reach the
        internal API. The sandbox host decides; a value it does not recognise fails
        closed rather than degrading to the Docker baseline.
        """
        value = explicit if explicit is not None else os.environ.get("SANDBOX_RUNTIME", "runc")
        value = value.strip()
        if value not in _KNOWN_RUNTIMES:
            raise RunnerError(
                "sandbox runner SANDBOX_RUNTIME must be 'runc' or 'runsc'", status_code=500
            )
        return value

    def ensure(self, session_id: UUID, request: EnsureSessionRequest) -> dict[str, object]:
        with self._locks.get(session_id):
            container = self._ensure_unlocked(session_id, request)
            return self._session_result(container, session_id, request.generation)

    def inspect(self, session_id: UUID) -> dict[str, object]:
        containers = self._containers(session_id)
        if not containers:
            raise RunnerError("sandbox session not found", status_code=404)
        container = containers[0]
        generation = int(container.labels[_GENERATION_LABEL])
        return self._session_result(container, session_id, generation)

    def execute(
        self,
        session_id: UUID,
        session_request: EnsureSessionRequest,
        request: ExecuteRequest,
    ) -> dict[str, object]:
        key = (session_id, request.generation, request.execution_id)
        with self._locks.get(session_id):
            self._require_profile(request.profile)
            self._resolve_request_runtime_profile(request.runtime_profile)
            cached = self._results.get(key)
            if cached is not None and self._hardened is None:
                return cached
            container = self._ensure_unlocked(session_id, session_request)
            self._check_hardened_execution(container, request)
            if cached is not None:
                return cached
            result = self._execute_unlocked(container, request)
            if result.get("status") != "killed":
                self._remember(key, result)
            return result

    def execute_existing(
        self, session_id: UUID, request: ExecuteRequest, transfer: Transfer | None = None
    ) -> dict[str, object]:
        """Execute only in an already-ensured matching generation."""
        key = (session_id, request.generation, request.execution_id)
        with self._locks.get(session_id):
            self._require_profile(request.profile)
            self._resolve_request_runtime_profile(request.runtime_profile)
            self._require_reconciled_generation(session_id, request.generation)
            cached = self._results.get(key)
            if cached is not None and (transfer is not None or cached.get("binary_settled")):
                raise RunnerError("sandbox execution already settled", status_code=409)
            if request.analytical and (self._hardened is None or transfer is None):
                raise RunnerError(
                    "analytical sandbox requires hardened binary execution", status_code=422
                )
            if transfer and transfer.inputs and self._hardened and not request.analytical:
                raise RunnerError(
                    "hardened binary inputs require analytical execution", status_code=422
                )
            if cached is not None and self._hardened is None:
                return cached
            matches = [
                value
                for value in self._containers(session_id)
                if int(value.labels[_GENERATION_LABEL]) == request.generation
            ]
            if not matches:
                raise RunnerError(
                    "sandbox session must be ensured before execution", status_code=409
                )
            container = matches[0]
            self._check_hardened_execution(container, request)
            if cached is not None:
                return cached
            result = (
                self._execute_analytical(session_id, container, request, transfer)
                if request.analytical and transfer is not None
                else self._execute_unlocked(container, request, transfer)
            )
            if result.get("status") != "killed":
                self._remember(key, result if transfer is None else {"binary_settled": True})
            return result

    def close(self, session_id: UUID, generation: int | None = None) -> None:
        # Do not wait on the execution lock: close/cancel is the recovery path for
        # an unbounded process. Removing the container terminates its active exec.
        closure = (session_id, generation)
        with self._analytical_lock:
            self._analytical_closing[closure] = self._analytical_closing.get(closure, 0) + 1
            operations = tuple(
                (key, operation)
                for key, operation in self._analytical_active.items()
                if key[0] == session_id and (generation is None or key[1] == generation)
            )
            # A create can return after a Docker list snapshot. Keep this Stop
            # pending even if the RPC settles during this sweep.
            pending = any(operation.creating is not None for _, operation in operations)
            for _, operation in operations:
                operation.stopping = True
        try:
            for _, operation in operations:
                operation.deadline.expire()
            if self._hardened is not None:
                try:
                    self._hardened.require_host(self._client)
                except HardenedProfileError as exc:
                    raise RunnerError(str(exc), status_code=503) from exc
            removed: set[str] = set()
            for container in self._containers(session_id, include_analytical=True):
                current = int(container.labels[_GENERATION_LABEL])
                if generation is None or current == generation:
                    self._remove(container)
                    if operations:
                        removed.add(container.name)
            if self._hardened is not None:
                removed.update(self._remove_analytical_volumes(session_id, generation))
            with self._analytical_lock:
                for key, operation in operations:
                    operation.unconfirmed.difference_update(removed)
                    if operation.creating is not None and operation.creating in removed:
                        operation.removed_during_create.add(operation.creating)
                    if operation.creating is not None or operation.unconfirmed:
                        pending = True
                    elif operation.finished:
                        self._analytical_active.pop(key, None)
        finally:
            with self._analytical_lock:
                self._analytical_closing[closure] -= 1
                if self._analytical_closing[closure] == 0:
                    del self._analytical_closing[closure]
        for key in tuple(self._results):
            if key[0] == session_id and (generation is None or key[1] == generation):
                self._results.pop(key, None)
                self._result_bytes.pop(key, None)
        if pending:
            raise RunnerError("analytical sandbox cleanup pending", status_code=503)

    def cancel(self, session_id: UUID, generation: int, execution_id: UUID) -> None:
        del execution_id  # container teardown is intentionally generation-wide
        self.close(session_id, generation)

    def _require_reconciled_generation(self, session_id: UUID, generation: int) -> None:
        with self._analytical_lock:
            operation = self._analytical_active.get((session_id, generation))
            if operation is not None and operation.unconfirmed:
                raise RunnerError("analytical sandbox cleanup pending", status_code=503)

    def _ensure_unlocked(self, session_id: UUID, request: EnsureSessionRequest) -> Any:
        self._require_profile(request.profile)
        self._resolve_request_runtime_profile(request.runtime_profile)
        self._require_reconciled_generation(session_id, request.generation)
        hardened_image = None
        if self._hardened is not None:
            self._require_hardened_bounds(request.container)
            if request.image != self._hardened.image:
                raise RunnerError(
                    "hardened sandbox image does not match the deployment", status_code=409
                )
            hardened_image = self._hardened_image_id()
        for container in self._containers(session_id):
            current = int(container.labels[_GENERATION_LABEL])
            if current == request.generation:
                container.reload()
                # A reused container was created under whatever runtime was configured
                # THEN. If this service has since been repinned (runc → runsc), keeping
                # it would go on executing model code under the weaker runtime while the
                # backend — and the runbook — believe gVisor is enforced. That silent
                # downgrade is exactly the window a half-restarted deploy opens, so the
                # ACTUAL runtime is inspected, not assumed from creation time. A mismatch
                # is handled like any other "not the container we want": remove it and
                # create a fresh one below. Recreating (rather than refusing) keeps the
                # session available — ADR-0020 §1 makes the environment a cache, not
                # durable storage — while guaranteeing nothing runs under the wrong one.
                actual = self._container_runtime(container)
                if actual is not None and actual != self._runtime:
                    self._remove(container)
                    break
                # Bounds are creation-time HostConfig (#589): a container
                # created under different cpu/memory/pid/scratch/output
                # bounds cannot be re-bounded in place, so recreate it
                # rather than silently execute under the stale limits.
                if (container.labels or {}).get(_BOUNDS_LABEL) != self._bounds_fingerprint(
                    request.container
                ) or not (
                    self._matches_hardened(container, request.container, hardened_image)
                    if hardened_image is not None
                    else self._matches_bounds(container, request.container)
                ):
                    self._remove(container)
                    break
                if container.status != "running":
                    container.start()
                return container
            self._remove(container)

        return self._launch(session_id, request, hardened_image)

    def _launch(
        self,
        session_id: UUID,
        request: EnsureSessionRequest,
        hardened_image: str | None,
        *,
        execution_id: UUID | None = None,
        input_volume: str | None = None,
        cleanup: contextlib.ExitStack | None = None,
        operation: _AnalyticalOperation | None = None,
    ) -> Any:
        # Preconditions of LAUNCH, checked before anything is created.
        self._require_agreed_runtime(request.container.runtime)
        launch_ref = hardened_image or self._require_local_image(request.image)
        labels = {
            _MANAGED_LABEL: "true",
            _SESSION_LABEL: str(session_id),
            _GENERATION_LABEL: str(request.generation),
            _OUTPUT_CAP_LABEL: str(self._effective_output_cap(request.container.output_bytes_cap)),
            _BOUNDS_LABEL: self._bounds_fingerprint(request.container),
            _WALL_CLOCK_LABEL: str(request.container.wall_clock_seconds or ""),
        }
        if self._hardened is not None:
            labels[HARDENED_LABEL] = self._hardened.daemon_id
        if execution_id is not None:
            labels[_ANALYTICAL_LABEL] = str(execution_id)
        environment = {
            **request.env,
            **(
                {
                    "HOME": "/workspace/.home",
                    "TMPDIR": "/workspace/.tmp",
                    "MPLCONFIGDIR": "/workspace/.tmp/matplotlib",
                    "PYTHONDONTWRITEBYTECODE": "1",
                }
                if request.container.scratch_bytes is not None
                else {}
            ),
        }
        # Docker SDK's run() pulls on ImageNotFound. The hardened path uses
        # create/start, so even a race with image removal cannot trigger a pull.
        containers = self._client.containers
        launch = containers.create if self._hardened is not None else containers.run
        bounds = self._resource_bounds(request.container, hardened=self._hardened is not None)
        if input_volume is not None:
            bounds["mounts"] = [
                _workspace_volume(request.container.scratch_bytes, hardened=True),
                _input_mount(input_volume, readonly=True),
            ]
        name = f"lumen-sandbox-{session_id}-{request.generation}"
        if execution_id is not None:
            name += f"-{execution_id}"
        create = partial(
            launch,
            launch_ref,
            command=HARDENED_IDLE_COMMAND if self._hardened is not None else _IDLE_COMMAND,
            **({"detach": True} if self._hardened is None else {}),
            name=name,
            labels=labels,
            environment=_HARDENED_ENV if self._hardened is not None else environment,
            network_mode="none",
            read_only=request.container.scratch_bytes is not None
            or request.container.read_only_rootfs,
            user=HARDENED_USER if self._hardened is not None else "0:0",
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            runtime=self._runtime,
            volumes=None,
            working_dir="/workspace",
            # Docker's --init mounts a host binary. In hardened mode PID 1
            # reaps descendants using the pinned image's Python instead.
            init=self._hardened is None,
            **({"privileged": False, "ipc_mode": "none"} if self._hardened is not None else {}),
            **bounds,
        )
        container = (
            create() if operation is None else self._create_analytical(operation, name, create)
        )
        if cleanup is not None:
            cleanup.callback(self._remove, container)
        check_deadline()
        container.reload()
        controls_match = (
            self._matches_hardened(container, request.container, hardened_image, input_volume)
            if hardened_image is not None
            else self._matches_bounds(container, request.container)
        )
        if not controls_match:
            self._remove(container)
            if self._hardened is not None:
                raise RunnerError(
                    "hardened sandbox container controls unavailable", status_code=503
                )
            raise RunnerError("sandbox container bounds could not be verified")
        if hardened_image is not None:
            check_deadline()
            container.start()
            container.reload()
            if container.status != "running" or not self._matches_hardened(
                container, request.container, hardened_image, input_volume
            ):
                self._remove(container)
                raise RunnerError(
                    "hardened sandbox container could not start safely", status_code=503
                )
        return container

    def _matches_hardened(
        self,
        container: Any,
        policy: ContainerPolicy,
        image_id: str,
        input_volume: str | None = None,
    ) -> bool:
        assert self._hardened is not None
        try:
            attrs = container.attrs
            host = attrs["HostConfig"]
            config = attrs["Config"]
            mounts = attrs["Mounts"]
            workspace = [mount for mount in mounts if mount.get("Destination") == _WORKSPACE]
            inputs = [mount for mount in mounts if mount.get("Destination") == _HARDENED_INPUTS]
            expected_host = {
                "Runtime": "runsc",
                "NetworkMode": "none",
                "Privileged": False,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"],
                "IpcMode": "none",
                "Init": False,
            }
            return (
                attrs.get("Image") == image_id
                and (container.labels or {}).get(HARDENED_LABEL) == self._hardened.daemon_id
                and config.get("User") == HARDENED_USER
                and config.get("Cmd") == HARDENED_IDLE_COMMAND
                and not config.get("Entrypoint")
                and curated_environment(config["Env"])
                and set(_HARDENED_ENV.items()).issubset(
                    tuple(entry.split("=", 1)) for entry in config["Env"]
                )
                and all(host.get(key) == value for key, value in expected_host.items())
                and host.get("PidMode") in {"", "private"}
                and all(
                    host.get(key) in {None, "", "private"}
                    for key in (
                        "UsernsMode",
                        "UTSMode",
                        "CgroupnsMode",
                    )
                )
                and not any(
                    host.get(key)
                    for key in (
                        "Binds",
                        "CapAdd",
                        "Devices",
                        "DeviceRequests",
                        "VolumesFrom",
                        "PortBindings",
                        "PublishAllPorts",
                        "Tmpfs",
                    )
                )
                and len(workspace) == 1
                and workspace[0].get("Type") == "volume"
                and workspace[0].get("Driver") == "local"
                and workspace[0].get("RW") is True
                and (
                    len(mounts) == len(host["Mounts"]) == 1
                    if input_volume is None
                    else (
                        len(mounts) == len(host["Mounts"]) == 2
                        and len(inputs) == 1
                        and inputs[0].get("Type") == "volume"
                        and inputs[0].get("Driver") == "local"
                        and inputs[0].get("Name") == input_volume
                        and inputs[0].get("RW") is False
                        and _input_mount(input_volume, readonly=True) in host["Mounts"]
                    )
                )
                and (container.labels or {}).get(_WALL_CLOCK_LABEL)
                == str(policy.wall_clock_seconds)
                and self._output_cap_of(container)
                == self._effective_output_cap(policy.output_bytes_cap)
                and self._matches_bounds(container, policy, hardened=True)
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            return False

    @staticmethod
    def _matches_bounds(container: Any, policy: ContainerPolicy, *, hardened: bool = False) -> bool:
        host = getattr(container, "attrs", {}).get("HostConfig", {})
        expected = {
            "Memory": policy.memory_bytes,
            "MemorySwap": policy.memory_bytes,
            "PidsLimit": policy.pids_limit,
            "NanoCpus": int(policy.cpus * 1_000_000_000) if policy.cpus else None,
        }
        if any(value is not None and host.get(key) != value for key, value in expected.items()):
            return False
        if host.get("ReadonlyRootfs", False) != (
            policy.scratch_bytes is not None or policy.read_only_rootfs
        ):
            return False
        if policy.scratch_bytes is not None:
            expected_mount = _workspace_volume(policy.scratch_bytes, hardened=hardened)
            workspace = [m for m in host.get("Mounts") or [] if m.get("Target") == _WORKSPACE]
            if not host.get("ReadonlyRootfs") or len(workspace) != 1:
                return False
            (mount,) = workspace
            if (
                mount.get("Type") != "volume"
                or mount.get("Source")
                or mount.get("ReadOnly")
                or mount.get("VolumeOptions") != expected_mount["VolumeOptions"]
            ):
                return False
        return True

    @staticmethod
    def _bounds_fingerprint(policy: ContainerPolicy) -> str:
        """Stable string of every creation-time bound, for the reuse check."""
        return "|".join(
            [
                str(policy.cpus),
                str(policy.memory_bytes),
                str(policy.pids_limit),
                str(policy.scratch_bytes),
                str(policy.wall_clock_seconds),
                str(policy.read_only_rootfs),
                str(DockerSandboxEngine._effective_output_cap(policy.output_bytes_cap)),
                "execution-process-cleanup-v1",
                "workspace-volume-v1",
                "bounded-mplconfig-v1",
            ]
        )

    @staticmethod
    def _resource_bounds(policy: ContainerPolicy, *, hardened: bool = False) -> dict[str, object]:
        """Engine flags for the bounds a caller asked for — none, unless asked.

        ADR-0020's shipped posture is an unbounded execution container, so an absent
        value stays absent: this returns an empty mapping and ``containers.run`` is
        called exactly as before. A deploy that wants a bound gets the real engine flag
        rather than a field the schema accepted and nothing read, which is the state
        ``output_bytes_cap`` was found in.
        """
        bounds: dict[str, object] = {}
        if policy.memory_bytes is not None:
            bounds["mem_limit"] = policy.memory_bytes
            bounds["memswap_limit"] = policy.memory_bytes
        if policy.pids_limit is not None:
            bounds["pids_limit"] = policy.pids_limit
        if policy.cpus is not None:
            # Docker expresses a fractional CPU budget in billionths of a core.
            bounds["nano_cpus"] = int(policy.cpus * 1_000_000_000)
        if policy.scratch_bytes is not None:
            # Scratch = the session workspace (#589). A sized tmpfs bounds
            # disk growth without depending on overlay quota support on
            # the host filesystem; tmpfs pages also count toward the
            # memory limit, so effective scratch is min(scratch, memory).
            # Mounted as a tmpfs-backed volume, never a tmpfs mount (#838).
            bounds["mounts"] = [_workspace_volume(policy.scratch_bytes, hardened=hardened)]
        return bounds

    def _create_analytical(
        self, operation: _AnalyticalOperation, name: str, create: Callable[[], Any]
    ) -> Any:
        check_deadline()
        with self._analytical_lock:
            if operation.stopping:
                raise RunnerError("sandbox generation closed", status_code=409)
            operation.creating = name
        try:
            return create()
        except BaseException:
            # The daemon may have acted even if its reply was lost. Keep this
            # exact name fenced until a teardown sees and removes the object.
            with self._analytical_lock:
                if name not in operation.removed_during_create:
                    operation.unconfirmed.add(name)
            raise
        finally:
            with self._analytical_lock:
                operation.creating = None

    def _execute_analytical(
        self, session_id: UUID, anchor: Any, request: ExecuteRequest, transfer: Transfer
    ) -> dict[str, object]:
        assert self._hardened is not None
        policy = self._require_hardened_bounds(request.container)
        image_id = self._hardened_image_id()
        assert policy.wall_clock_seconds is not None
        budgets: list[float] = [policy.wall_clock_seconds]
        if request.wall_clock_seconds is not None:
            budgets.append(request.wall_clock_seconds)
        if request.deadline_unix is not None:
            budgets.append(request.deadline_unix - time.time())
        operation = _AnalyticalOperation(ExecutionDeadline(min(budgets)))
        key = (session_id, request.generation)
        # Register a short generation fence. Docker calls and permit cleanup
        # run outside this lock so independent Stop requests remain runnable.
        with self._analytical_lock:
            if key in self._analytical_closing or (session_id, None) in self._analytical_closing:
                raise RunnerError("sandbox generation closed", status_code=409)
            if (
                key in self._analytical_active
                or len(self._analytical_active) >= _MAX_ANALYTICAL_OPERATIONS
            ):
                raise RunnerError("analytical sandbox cleanup pending", status_code=503)
            self._analytical_active[key] = operation
        token = current_deadline.set(operation.deadline)
        cleanup = contextlib.ExitStack()
        try:
            check_deadline()
            if not self._container_running(anchor):
                raise RunnerError("sandbox generation closed", status_code=409)
            check_deadline()
            volume_name = f"lumen-inputs-{session_id}-{request.generation}-{request.execution_id}"
            labels = {
                _MANAGED_LABEL: "true",
                _SESSION_LABEL: str(session_id),
                _GENERATION_LABEL: str(request.generation),
                _ANALYTICAL_LABEL: str(request.execution_id),
                HARDENED_LABEL: self._hardened.daemon_id,
            }
            size = sum(file.manifest.size for file in transfer.inputs)
            create_volume = partial(
                self._client.volumes.create,
                name=volume_name,
                driver="local",
                driver_opts={
                    "type": "tmpfs",
                    "device": "tmpfs",
                    "o": f"size={size + 1024 * 1024},nosuid,nodev,noexec,mode=0755",
                },
                labels=labels,
            )
            volume = self._create_analytical(operation, volume_name, create_volume)
            cleanup.callback(self._remove_volume, volume)
            staging_name = f"{volume_name}-staging"
            create_staging = partial(
                self._client.containers.create,
                image_id,
                name=staging_name,
                labels=labels,
                command=HARDENED_IDLE_COMMAND,
                network_mode="none",
                read_only=True,
                user=HARDENED_USER,
                runtime="runsc",
                privileged=False,
                ipc_mode="none",
                init=False,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                mounts=[_input_mount(volume_name, readonly=False)],
                mem_limit=policy.memory_bytes,
                memswap_limit=policy.memory_bytes,
                pids_limit=policy.pids_limit,
                environment={},
                working_dir="/",
            )
            staging = self._create_analytical(operation, staging_name, create_staging)
            cleanup.callback(self._remove, staging)
            check_deadline()
            staging.start()
            self._stage_binary_files(staging, transfer, _STAGING_DIRECTORY)
            check_deadline()
            if not self._container_running(anchor):
                raise RunnerError("sandbox generation closed", status_code=409)
            check_deadline()
            workload = self._launch(
                session_id,
                EnsureSessionRequest(
                    generation=request.generation,
                    profile=request.profile,
                    image=self._hardened.image,
                    container=policy,
                ),
                image_id,
                execution_id=request.execution_id,
                input_volume=volume_name,
                cleanup=cleanup,
                operation=operation,
            )
            self._exec_checked(workload, ["python3", "-I", "-S", "-c", HARDENED_INPUTS_CHECK])
            # Keep the staging mount alive until the workload holds the tmpfs.
            # Retire the writer before any model-authored Python starts.
            self._remove(staging)
            check_deadline()
            return self._execute_unlocked(workload, request, transfer)
        finally:
            current_deadline.reset(token)
            try:
                cleanup.close()
            finally:
                with self._analytical_lock:
                    operation.finished = True
                    if not operation.unconfirmed:
                        self._analytical_active.pop(key, None)

    def _execute_unlocked(
        self, container: Any, request: ExecuteRequest, transfer: Transfer | None = None
    ) -> dict[str, object]:
        configured = (container.labels or {}).get(_WALL_CLOCK_LABEL)
        budgets: list[float] = [
            value
            for value in (int(configured) if configured else None, request.wall_clock_seconds)
            if value is not None
        ]
        if request.deadline_unix is not None:
            budgets.append(request.deadline_unix - time.time())
        if (pending := check_deadline()) is not None:
            budgets.append(pending)
        if budgets and min(budgets) <= 0:
            self._remove(container)
            return {
                "status": "timeout",
                "termination_reason": "sandbox_limit_wall_clock",
                "exit_code": None,
                "stdout": "",
                "stderr": "Execution deadline expired in the queue.",
                "duration_ms": 0,
                "output_files": [],
                "image_digest": self._image_digest(container),
            }
        # Analytical staging and model execution share the Stop fence and
        # wall-clock budget already registered for this generation.
        deadline = current_deadline.get() or ExecutionDeadline(min(budgets) if budgets else None)
        token = current_deadline.set(deadline)
        timed_out = deadline.expired
        timer = None
        started = time.monotonic()
        baseline: dict[str, str] | None = None

        def stop_processes() -> None:
            nonlocal baseline
            if baseline is not None and self._container_running(container):
                self._stop_execution_processes(container, baseline)
                baseline = None

        if budgets:

            def expire() -> None:
                deadline.expire()
                with contextlib.suppress(Exception):
                    container.remove(force=True, v=True)

            timer = threading.Timer(min(budgets), expire)
            timer.daemon = True
            timer.start()
        try:
            baseline = self._snapshot_processes(container)
            try:
                result = self._execute_body(
                    container, request, stop_processes=stop_processes, transfer=transfer
                )
            finally:
                try:
                    stop_processes()
                except Exception:
                    # A failed cleanup cannot leave unaccounted work in a reusable
                    # container, even when preparation failed before model dispatch.
                    self._remove(container)
                    raise
        except Exception as exc:
            with contextlib.suppress(TimeoutError):
                check_deadline()
            reason = self._resource_reason(str(exc))
            if not timed_out.is_set() and reason is None:
                raise
            result = {
                "status": "failed",
                "exit_code": None,
                "stdout": "",
                "stderr": str(exc),
                "output_files": [],
                "termination_reason": reason,
            }
        finally:
            if timer is not None:
                timer.cancel()
                timer.join()
            current_deadline.reset(token)
        if timed_out.is_set():
            if transfer is not None:
                transfer.clear_outputs()
            result.update(
                status="timeout",
                exit_code=None,
                output_files=[],
                stderr="Code execution exceeded its time limit and was stopped.",
                termination_reason="sandbox_limit_wall_clock",
            )
        reason = str(result.get("termination_reason", ""))
        if reason.startswith("sandbox_limit_"):
            if self._hardened is not None or self._container_running(container):
                self._remove(container)
            if result["status"] == "succeeded":
                result["status"] = "failed"
        result["duration_ms"] = int((time.monotonic() - started) * 1000)
        result.setdefault("image_digest", self._image_digest(container))
        return result

    @staticmethod
    def _cgroup_event(container: Any, filename: str, counter: str) -> int:
        # cgroup v2 signals catch a child OOM or a caught fork/thread failure.
        # Runtimes that omit these files fall back to OOMKilled/error attribution.
        try:
            result = container.exec_run(["cat", f"/sys/fs/cgroup/{filename}"], demux=True)
            if result.exit_code != 0:
                return 0
            stdout = result.output[0] or b""
            for line in stdout.decode().splitlines():
                name, value = line.split()
                if name == counter:
                    return int(value)
        except Exception:
            pass
        return 0

    @staticmethod
    def _resource_reason(message: str) -> str | None:
        message = message.lower()
        if "no space left on device" in message:
            return "sandbox_limit_scratch"
        if "resource temporarily unavailable" in message or "can't start new thread" in message:
            return "sandbox_limit_pids"
        if "memoryerror" in message or "cannot allocate memory" in message:
            return "sandbox_limit_memory"
        return None

    @staticmethod
    def _snapshot_processes(container: Any) -> dict[str, str]:
        check_deadline()
        outcome = container.exec_run(["python3", "-I", "-S", "-c", PROCESS_SNAPSHOT], demux=True)
        if outcome.exit_code != 0:
            raise RunnerError("could not snapshot sandbox processes")
        return json.loads(outcome.output[0])

    @staticmethod
    def _stop_execution_processes(container: Any, baseline: dict[str, str]) -> None:
        DockerSandboxEngine._exec_checked(
            container, ["python3", "-I", "-S", "-c", PROCESS_CLEANUP, json.dumps(baseline)]
        )

    def _execute_body(
        self,
        container: Any,
        request: ExecuteRequest,
        *,
        stop_processes: Callable[[], None],
        transfer: Transfer | None = None,
    ) -> dict[str, object]:
        run_root = f"/workspace/.lumen/runs/{request.execution_id}"
        output_dir = f"{run_root}/output"
        if self._hardened is not None:
            self._exec_checked(container, ["python3", "-I", "-S", "-c", HARDENED_WORKSPACE_CHECK])
            self._stage_hardened_run(container, request)
            self._exec_checked(
                container, ["mkdir", "-p", _HARDENED_ENV["HOME"], _HARDENED_ENV["TMPDIR"]]
            )
        else:
            self._exec_checked(
                container,
                [
                    "mkdir",
                    "-p",
                    output_dir,
                    "/workspace/inputs",
                    "/workspace/.home",
                    "/workspace/.tmp",
                ],
            )

        active_profile = self._resolve_request_runtime_profile(request.runtime_profile)
        resolved_packages: list[dict[str, str]] = (
            active_profile.resolved_manifest() if not active_profile.allow_runtime_installs else []
        )
        if request.packages:
            if not active_profile.allow_runtime_installs:
                raise RunnerError(
                    f"runtime profile {active_profile.profile_id!r} does not permit "
                    "runtime package installation",
                    status_code=422,
                )
            packages = self._validated_packages(tuple(request.packages))
            if self._package_lockfile is None:
                raise RunnerError(
                    "hash-locked package resolution requires a curated package lockfile",
                    status_code=422,
                )
            try:
                closure = self._package_lockfile.resolve_closure(
                    packages,
                    denied=request.denied_packages,
                    python_version=active_profile.python_version,
                    abi=active_profile.abi,
                    platform=active_profile.platform,
                )
            except PackageLockError as exc:
                raise RunnerError(str(exc), status_code=422) from exc
            with tempfile.TemporaryDirectory(prefix="lumen-wheels-") as temp:
                wheelhouse = Path(temp)
                lock_requirements = wheelhouse / "requirements.lock.txt"
                lock_requirements.write_text(closure.requirements_text(), encoding="utf-8")
                check_deadline()
                if self._wheelhouse_dir is not None:
                    try:
                        stage_wheels_from_local_wheelhouse(
                            closure, self._wheelhouse_dir, wheelhouse
                        )
                    except PackageLockError as exc:
                        raise RunnerError(str(exc), status_code=422) from exc
                elif self._custom_downloader is not None:
                    self._custom_downloader(packages, wheelhouse)
                else:
                    self._download_locked_packages(lock_requirements, wheelhouse)
                check_deadline()
                # Verify wheel-only (no sdists), transitive denials, exact closure parity,
                # and SHA-256 hashes BEFORE a single wheel is staged into the container.
                try:
                    resolved_packages = closure.verify_wheelhouse(
                        wheelhouse,
                        python_version=active_profile.python_version,
                        abi=active_profile.abi,
                        platform=active_profile.platform,
                    )
                except PackageLockError as exc:
                    raise RunnerError(str(exc), status_code=422) from exc
                self._put_directory(container, wheelhouse, f"{run_root}/wheelhouse")
            self._exec_checked(
                container,
                [
                    "python3",
                    "-I",
                    "-m",
                    "pip",
                    "--isolated",
                    "install",
                    "--no-cache-dir",
                    "--require-hashes",
                    "--only-binary=:all:",
                    "--no-deps",
                    "--upgrade",
                    "--target",
                    f"{run_root}/packages",
                    "--no-index",
                    "--find-links",
                    f"{run_root}/wheelhouse",
                    "-r",
                    f"{run_root}/wheelhouse/requirements.lock.txt",
                ],
                workdir="/",
                environment={"PIP_CONFIG_FILE": "/dev/null"},
            )
            self._exec_checked(
                container,
                [
                    "python3",
                    "-I",
                    "-S",
                    "-c",
                    PACKAGE_REPLACE,
                    json.dumps([p["name"] for p in resolved_packages]),
                    f"{run_root}/packages",
                ],
            )

        # Tenant bytes are staged only after package acquisition/installation.
        code_path = f"{run_root}/main.py"
        if self._hardened is None:
            if transfer is not None and transfer.inputs:
                self._stage_binary_files(container, transfer, _WORKSPACE, prefix="inputs")
            for value in request.inputs:
                check_deadline()
                target = self._safe_input_path(value.dest_path)
                self._put_bytes(container, target, base64.b64decode(value.data_b64, validate=True))
                self._exec_checked(container, ["chmod", "0444", target])
            self._put_bytes(container, code_path, request.code.encode("utf-8"))
        # The engine's own path wins: it is what `_collect_outputs` reads from, so a
        # caller-supplied value could otherwise tell the model to write somewhere
        # collection never looks (silent zero-artifact success).
        env = {"LUMEN_OUTPUT_DIR": output_dir}
        if not active_profile.duckdb_external_access:
            env["LUMEN_DUCKDB_DISABLE_EXTERNAL_ACCESS"] = "1"
        started = time.monotonic()
        termination_reason = "completed"
        before_oom = self._cgroup_event(container, "memory.events", "oom_kill")
        before_pids = self._cgroup_event(container, "pids.events", "max")
        try:
            exit_code, stdout, stderr = self._exec_streaming(
                container,
                ["python3", "-I", "-B", "-u", "-c", MODEL_LAUNCH, code_path, request.profile],
                workdir=_HARDENED_WORKDIR if self._hardened is not None else _WORKSPACE,
                environment=env,
            )
            container.reload()
            state = getattr(container, "attrs", {}).get("State", {})
            if state.get("OOMKilled") or (
                self._cgroup_event(container, "memory.events", "oom_kill") > before_oom
            ):
                stderr = "Code execution exceeded its memory limit and was stopped."
                status = "killed"
                termination_reason = "sandbox_limit_memory"
            elif exit_code != 0 and not self._container_running(container):
                # Docker returns exit 137 rather than raising when cancel removes a
                # container during exec. Treat any non-zero outcome from a container
                # that no longer exists/runs as killed; a user process exiting 137
                # while its container remains healthy is still a normal failure.
                exit_code = None
                stdout = ""
                stderr = "Code execution was cancelled or the sandbox container stopped."
                status = "killed"
                termination_reason = "killed"
            elif self._cgroup_event(container, "pids.events", "max") > before_pids:
                status = "failed"
                termination_reason = "sandbox_limit_pids"
            elif exit_code is None:
                # Docker never reported how the code exited (#561). Fail closed: an
                # unknown outcome is never a success.
                note = "The sandbox could not confirm the code's exit status; treated as failed."
                stderr = f"{stderr}\n{note}" if stderr else note
                status = "failed"
                termination_reason = "failed"
            else:
                status = "succeeded" if exit_code == 0 else "failed"
                termination_reason = self._resource_reason(stderr) or (
                    "completed" if exit_code == 0 else "failed"
                )
        except Exception as exc:
            if self._container_running(container):
                raise RunnerError(f"sandbox execution failed: {exc}") from exc
            exit_code, stdout, stderr = None, "", "Sandbox container stopped."
            status, termination_reason = "killed", "killed"
        stop_processes()
        duration_ms = int((time.monotonic() - started) * 1000)
        output_files: list[dict[str, object]] = []
        truncated = False
        if status in ("succeeded", "failed"):
            budget = self._output_cap_of(container)
            if transfer is None:
                budget = min(budget, MAX_LEGACY_BYTES)
            output_files, truncated = self._collect_outputs(container, output_dir, budget, transfer)
            if truncated:
                if termination_reason == "completed":
                    termination_reason = "sandbox_limit_output"
                note = (
                    f"Only part of the output directory was collected: it exceeded the "
                    f"{budget}-byte limit for one execution. Write fewer or smaller files."
                )
                stderr = f"{stderr}\n{note}" if stderr else note
        if "[output truncated at " in stdout or "[output truncated at " in stderr:
            termination_reason = "sandbox_limit_output"
        output_bytes = len(stdout.encode()) + len(stderr.encode())
        return {
            "status": status,
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "duration_ms": duration_ms,
            "image_digest": self._image_digest(container),
            "runtime_profile": active_profile.profile_id,
            "runtime_profile_manifest_sha256": active_profile.manifest_sha256,
            "output_files": output_files,
            "output_collection_incomplete": truncated
            if status in ("succeeded", "failed")
            else None,
            # What was actually installed, transitive dependencies included (#509).
            # `code_runs.requested_packages` records only what the model ASKED for, so
            # a run that pulled in thirty distributions audited as one.
            "resolved_packages": resolved_packages,
            "resource_usage": {"output_bytes": output_bytes},
            "termination_reason": termination_reason,
        }

    def _require_agreed_runtime(self, requested: str) -> None:
        """Refuse a session whose caller believes in a different runtime than this one.

        The launched runtime is always ``self._runtime`` — a caller cannot select it.
        But silently overriding a disagreement hides the dangerous direction of it:
        both sides read the same ``SANDBOX_RUNTIME``, so they diverge only when an
        operator changed it and restarted the backend without recreating this service,
        which would leave a deploy that believes it is on gVisor launching containers
        under plain ``runc``. Refusing names both values instead.
        """
        if requested != self._runtime:
            raise RunnerError(
                f"sandbox runtime mismatch: this runner is configured for "
                f"'{self._runtime}' but the session asked for '{requested}'",
                status_code=409,
            )

    def _require_local_image(self, image: str) -> str:
        """Resolve an image the host daemon ALREADY has, and return its immutable id.

        docker-py's ``ContainerCollection.run`` catches ``ImageNotFound`` and pulls
        before retrying (docker 7.1.0, ``containers.py``). Relying on that, a typo'd or
        tampered ``SANDBOX_IMAGE`` turns into a registry fetch performed by the single
        process that holds the Docker socket — and the fetched image then executes as
        contained root. Resolving it first keeps image provenance an operator decision
        (build it, or ``docker pull`` the digest onto this host) and makes the failure
        an honest 503 instead of a silent download.

        A daemon that cannot answer at all lands here too: that is fail-closed by
        design — no session, no execution.

        Returning the resolved **id** closes the remaining TOCTOU window. Checking
        the reference here and then handing ``containers.run`` the same *reference*
        leaves a gap: if the image is pruned in between, docker-py's ImageNotFound
        arm pulls it after all. A local id (``sha256:…``) is not a pullable
        reference, so the same arm fails instead of fetching — and the container is
        launched from the exact bytes just verified, not from whatever the tag points
        at a moment later.
        """
        try:
            resolved = self._client.images.get(image)
        except Exception as exc:
            raise RunnerError(
                "sandbox execution image is not present on the host daemon", status_code=503
            ) from exc
        image_id = getattr(resolved, "id", None)
        return image_id if isinstance(image_id, str) and image_id else image

    def _containers(self, session_id: UUID, *, include_analytical: bool = False) -> list[Any]:
        containers = self._client.containers.list(
            all=True,
            filters={"label": [f"{_MANAGED_LABEL}=true", f"{_SESSION_LABEL}={session_id}"]},
        )
        return [
            container
            for container in containers
            if include_analytical or _ANALYTICAL_LABEL not in (container.labels or {})
        ]

    def _remove_analytical_volumes(
        self, session_id: UUID | None = None, generation: int | None = None
    ) -> set[str]:
        assert self._hardened is not None
        labels = [f"{HARDENED_LABEL}={self._hardened.daemon_id}", _ANALYTICAL_LABEL]
        if session_id is not None:
            labels.append(f"{_SESSION_LABEL}={session_id}")
        if generation is not None:
            labels.append(f"{_GENERATION_LABEL}={generation}")
        removed = set()
        for volume in self._client.volumes.list(filters={"label": labels}):
            self._remove_volume(volume)
            removed.add(volume.name)
        return removed

    @staticmethod
    def _remove_volume(volume: Any) -> None:
        try:
            volume.remove()
        except NotFound:
            pass

    @staticmethod
    def _remove(container: Any) -> None:
        try:
            # ``v=True`` deletes the anonymous workspace volume with its container.
            container.remove(force=True, v=True)
        except NotFound:
            return
        except Exception as exc:
            raise RunnerError("could not destroy sandbox container") from exc

    @staticmethod
    def _container_running(container: Any) -> bool:
        try:
            container.reload()
            return container.status == "running"
        except Exception:
            return False

    def _session_result(
        self, container: Any, session_id: UUID, generation: int
    ) -> dict[str, object]:
        return {
            "sandbox_session_id": str(session_id),
            "generation": generation,
            "status": "active",
            "image_digest": self._image_digest(container),
        }

    def _image_digest(self, container: Any) -> str:
        if self._hardened is not None:
            return self._hardened.image
        try:
            return str(container.image.attrs.get("RepoDigests", [container.image.id])[0])
        except Exception:
            return "unknown"

    @staticmethod
    def _validated_packages(packages: tuple[str, ...]) -> tuple[str, ...]:
        for raw in packages:
            try:
                parsed = Requirement(raw)
            except InvalidRequirement as exc:
                raise RunnerError("invalid package requirement", status_code=422) from exc
            if parsed.url is not None:
                raise RunnerError("direct URL packages are not permitted", status_code=422)
            if not _DISTRIBUTION_NAME.fullmatch(parsed.name):
                raise RunnerError("invalid package distribution name", status_code=422)
        return packages

    @staticmethod
    def _download_locked_packages(requirements_file: Path, destination: Path) -> None:
        """Fetch binary wheels from an allowlisted mirror using ``--require-hashes``.

        Closes ADR-0013 line 71 and implements ADR-0038 §5 (#1067):
        - Refuses public PyPI fail-closed: ``SANDBOX_PACKAGE_INDEX_URL`` must point to an
          explicit internal mirror (or pre-stage wheels via ``SANDBOX_WHEELHOUSE_DIR`` so
          no network download runs on the Docker-socket holder at all).
        - Passes ONLY the generated hash-locked ``requirements.lock.txt`` with
          ``--require-hashes --only-binary=:all: --no-deps`` — zero unpinned CLI package args.
        """
        index_url = os.environ.get(_INDEX_URL_ENV, "").strip()
        if not index_url:
            raise RunnerError(
                "hash-locked package download requires SANDBOX_PACKAGE_INDEX_URL "
                "or a pre-staged SANDBOX_WHEELHOUSE_DIR (public PyPI is disabled)",
                status_code=422,
            )
        command = [
            sys.executable,
            "-m",
            "pip",
            "download",
            "--require-hashes",
            "--only-binary=:all:",
            "--no-deps",
            "--index-url",
            index_url,
            "--dest",
            os.fspath(destination),
            "-r",
            os.fspath(requirements_file),
        ]
        deadline = current_deadline.get() or ExecutionDeadline(None)
        deadline.remaining()
        process = subprocess.Popen(  # noqa: S603
            command, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

        def stop_group() -> None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)

        try:
            with deadline.watch(stop_group):
                try:
                    returncode = process.wait(timeout=deadline.remaining())
                except subprocess.TimeoutExpired:
                    deadline.expire()
                    raise TimeoutError("package acquisition exceeded execution deadline") from None
                deadline.remaining()
                if returncode:
                    raise RunnerError(
                        "an approved hash-locked package could not be downloaded", status_code=422
                    )
        finally:
            # Also reap descendants if the resolver parent exits before them.
            stop_group()
            process.wait()

    @staticmethod
    def _download_binary_packages(packages: tuple[str, ...], destination: Path) -> None:
        """Disabled unhashed public-index fetch path — fail closed (#1067)."""
        del packages, destination
        raise RunnerError(
            "unhashed package downloads are forbidden; configure a curated package lockfile",
            status_code=422,
        )

    @staticmethod
    def _resolved_wheelhouse(destination: Path) -> list[dict[str, str]]:
        """Every distribution pip actually resolved, with the digest of its artefact.

        The wheelhouse IS the install manifest: ``pip install --no-index --find-links``
        takes what is here, so this is the only accurate answer to "what did this run
        install". ``code_runs.requested_packages`` recorded only the TOP-LEVEL names, so
        a run that pulled in thirty transitive distributions audited as one (#509).

        The digest is recorded whether or not hashes were pre-pinned. Without a
        lockfile it does not PROVE the artefact was the intended one — nothing here can
        — but it makes the run reproducible and lets an operator answer "was this the
        wheel later found to be malicious?" after the fact.
        """
        resolved: list[dict[str, str]] = []
        for wheel in sorted(destination.glob("*.whl")):
            check_deadline()
            digest = hashlib.sha256()
            with wheel.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    check_deadline()
                    digest.update(chunk)
            parts = wheel.name[:-4].split("-")
            resolved.append(
                {
                    "name": _wheel_distribution(wheel.name),
                    "version": parts[1] if len(parts) > 1 else "",
                    "sha256": digest.hexdigest(),
                }
            )
        return resolved

    @staticmethod
    def _refuse_denied_dependencies(destination: Path, denied: tuple[str, ...]) -> None:
        """Refuse the run if a DENIED distribution was resolved, at any depth (#509).

        The backend applies the deny list to what the model ASKED for. This applies it
        to what pip actually RESOLVED, which is a different set and the one that gets
        installed. The concrete case from the issue: an admin denies ``urllib3`` to keep
        a known-vulnerable version out and allows ``requests``; the model requests
        ``requests``; ``urllib3`` arrives as a dependency and is installed anyway, and
        the audit row says only ``["requests"]``.

        Refuses the whole run rather than dropping the offending wheel: removing one
        distribution from a resolved set produces a broken install, and handing the
        model a half-working environment is worse than a clear refusal.
        """
        if not denied:
            return
        # Legacy clients may send a requirement. Its name denies the entire
        # distribution, regardless of version constraints, extras or markers.
        try:
            denied_names = {canonicalize_name(Requirement(value.strip()).name) for value in denied}
        except InvalidRequirement as exc:
            raise RunnerError(
                "The tenant's package deny list contains an unrecognised distribution name.",
                status_code=422,
            ) from exc
        for wheel in sorted(destination.glob("*.whl")):
            name = _wheel_distribution(wheel.name)
            if name in denied_names:
                raise RunnerError(
                    f"package {name!r} is denied for this tenant and was resolved as a "
                    "dependency",
                    status_code=422,
                )

    @staticmethod
    def _safe_input_path(raw: str) -> str:
        path = PurePosixPath(raw)
        parts = tuple(part for part in path.parts if part not in ("", "/", "."))
        if not parts or ".." in parts:
            raise RunnerError("invalid staged-input path", status_code=422)
        return str(PurePosixPath("/workspace/inputs", *parts))

    @staticmethod
    def _stage_hardened_run(container: Any, request: ExecuteRequest) -> None:
        """Write root-owned staged files without a root process in the workload."""
        assert request.container is not None and request.container.scratch_bytes is not None
        code = request.code.encode("utf-8")
        cap = min(request.container.scratch_bytes, _HARDENED_STAGED_BYTES_CAP)
        # Bound decoding and the archive before allocating either.
        encoded_size = sum(len(item.data_b64) for item in request.inputs)
        if (
            len(request.inputs) > _HARDENED_STAGED_FILES_CAP
            or len(code) + encoded_size * 3 // 4 > cap
        ):
            raise RunnerError("hardened sandbox input budget exceeded", status_code=422)
        run_root = f".lumen/runs/{request.execution_id}"
        directories = {
            ".lumen": 0,
            ".lumen/runs": 0,
            run_root: 0,
            "work": HARDENED_UID,
            f"{run_root}/output": HARDENED_UID,
        }
        if not request.analytical:
            directories["inputs"] = 0
        files = {f"{run_root}/main.py": code}
        for value in request.inputs:
            target = PurePosixPath(DockerSandboxEngine._safe_input_path(value.dest_path))
            relative = target.relative_to(_WORKSPACE)
            name = str(relative)
            if name in files:
                raise RunnerError("duplicate sandbox input path", status_code=422)
            try:
                files[name] = base64.b64decode(value.data_b64, validate=True)
            except ValueError as exc:
                raise RunnerError("invalid sandbox input encoding", status_code=422) from exc
            directories.update({str(parent): 0 for parent in relative.parents if parent.parts})
        if files.keys() & directories.keys():
            raise RunnerError("conflicting sandbox input paths", status_code=422)
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            for name, owner in sorted(directories.items()):
                member = tarfile.TarInfo(name)
                member.type = tarfile.DIRTYPE
                member.uid = member.gid = owner
                member.mode = 0o700 if owner else 0o755
                tar.addfile(member)
            for name, data in files.items():
                check_deadline()
                member = tarfile.TarInfo(name)
                member.mode = 0o444
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        check_deadline()
        if not container.put_archive(_WORKSPACE, archive.getvalue()):
            raise RunnerError("could not stage hardened sandbox bytes")

    @staticmethod
    def _stage_binary_files(
        container: Any, transfer: Transfer, target: str, *, prefix: str = ""
    ) -> None:
        members = [
            (PurePosixPath(prefix) / relative_input_path(file.manifest.dest_path), file)
            for file in transfer.inputs
        ]
        directories = {parent for path, _ in members for parent in path.parents if parent.parts}
        with tempfile.TemporaryFile() as archive:
            with tarfile.open(fileobj=archive, mode="w|") as tar:
                for path in sorted(directories):
                    check_deadline()
                    member = tarfile.TarInfo(str(path))
                    member.type = tarfile.DIRTYPE
                    member.mode = 0o755
                    tar.addfile(member)
                for path, file in members:
                    check_deadline()
                    file.body.seek(0)
                    member = tarfile.TarInfo(str(path))
                    member.mode = 0o444
                    member.size = file.manifest.size
                    tar.addfile(member, file.body)
            archive.seek(0)
            check_deadline()
            if members and not container.put_archive(target, archive):
                raise RunnerError("could not stage sandbox input bytes")

    @staticmethod
    def _put_bytes(container: Any, target: str, data: bytes) -> None:
        path = PurePosixPath(target)
        archive = io.BytesIO()
        check_deadline()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            info = tarfile.TarInfo(path.name)
            info.size = len(data)
            info.mode = 0o600
            tar.addfile(info, io.BytesIO(data))
        DockerSandboxEngine._exec_checked(container, ["mkdir", "-p", str(path.parent)])
        if not container.put_archive(str(path.parent), archive.getvalue()):
            raise RunnerError("could not stage sandbox bytes")

    @staticmethod
    def _put_directory(container: Any, source: Path, target: str) -> None:
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            for path in sorted(source.iterdir()):
                check_deadline()
                tar.add(path, arcname=path.name, recursive=False)
        DockerSandboxEngine._exec_checked(container, ["mkdir", "-p", target])
        if not container.put_archive(target, archive.getvalue()):
            raise RunnerError("could not stage package wheels")

    @staticmethod
    def _exec_checked(container: Any, command: list[str], **options: Any) -> None:
        check_deadline()
        outcome = container.exec_run(command, demux=True, **options)
        if int(outcome.exit_code) != 0:
            output = outcome.output
            detail = " ".join((part or b"").decode("utf-8", "replace") for part in output)
            raise RunnerError(
                f"sandbox preparation command failed: {detail[:1024]}", status_code=422
            )

    @staticmethod
    def _effective_output_cap(requested: int | None) -> int:
        """The session's output budget: what was asked for, never above the ceiling."""
        if requested is None or requested > _OUTPUT_BYTES_CEILING:
            return _OUTPUT_BYTES_CEILING
        return max(requested, 1)

    @staticmethod
    def _output_cap_of(container: Any) -> int:
        """Read the budget the generation was created with; anything odd fails closed."""
        try:
            value = int(str((container.labels or {}).get(_OUTPUT_CAP_LABEL)))
        except (TypeError, ValueError):
            return _OUTPUT_BYTES_CEILING
        if value < 1:
            return _OUTPUT_BYTES_CEILING
        return min(value, _OUTPUT_BYTES_CEILING)

    def _exec_streaming(
        self, container: Any, command: list[str], *, workdir: str, environment: dict[str, str]
    ) -> tuple[int | None, str, str]:
        """Run MODEL code, draining its output through a bounded buffer (#519 part 1).

        `container.exec_run(demux=True)` buffers the process's ENTIRE stdout/stderr
        before returning, so `print("x" * 2_000_000_000)` allocated two gigabytes
        inside the runner — the single Docker-socket holder, capped at 1 GiB in
        compose — no matter what output cap was configured. The cap clipped what was
        RETAINED, which is a different thing from what is READ, and ADR-0013 §G7's
        memory bound was therefore qualified rather than met.

        The low-level API streams instead: chunks arrive as they are produced, and
        anything past the retention cap is discarded as it arrives rather than
        accumulated and trimmed at the end. Peak is the cap plus one chunk.

        Draining CONTINUES after the cap is reached rather than breaking out. Closing
        the stream early would leave the daemon writing into a pipe nobody reads,
        which blocks the model's process instead of letting it run to completion — a
        run that printed too much would hang rather than finish with clipped output.
        The bytes are read and dropped, which costs I/O but no memory.

        Only the model-code exec uses this. Setup commands (`chmod`, `pip install`)
        keep `exec_run`: their output is bounded by construction, and giving them the
        streaming path would widen the seam every test fake has to implement for no
        gain in safety.
        """
        api = self._client.api
        handle = api.exec_create(
            container.id,
            command,
            workdir=workdir,
            environment=environment,
            stdout=True,
            stderr=True,
        )
        exec_id = handle["Id"] if isinstance(handle, dict) else handle
        out_parts: list[str] = []
        err_parts: list[str] = []
        # One lookahead character distinguishes clipping from an exact-cap result.
        out_left = _MAX_STREAM_CHARS + 1
        err_left = _MAX_STREAM_CHARS + 1
        out_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        err_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        stream = api.exec_start(exec_id, stream=True, demux=True)
        try:
            for chunk in stream:
                out_chunk, err_chunk = chunk if isinstance(chunk, tuple) else (chunk, None)
                if out_chunk and out_left > 0:
                    text = out_decoder.decode(out_chunk)[:out_left]
                    out_parts.append(text)
                    out_left -= len(text)
                if err_chunk and err_left > 0:
                    text = err_decoder.decode(err_chunk)[:err_left]
                    err_parts.append(text)
                    err_left -= len(text)
            out_parts.append(out_decoder.decode(b"", final=True)[:out_left])
            err_parts.append(err_decoder.decode(b"", final=True)[:err_left])
        finally:
            # docker-py's stream generator owns a socket; an abandoned one leaks the
            # connection and, with it, a daemon-side writer.
            close = getattr(stream, "close", None)
            if callable(close):
                close()
        exit_code = self._settled_exit_code(api, exec_id)
        return exit_code, self._clip("".join(out_parts)), self._clip("".join(err_parts))

    @staticmethod
    def _settled_exit_code(api: Any, exec_id: str) -> int | None:
        """The exec's exit status, or ``None`` when Docker never reports one (#561).

        The output stream ends at pipe EOF, which is NOT process exit: model code can
        close stdout/stderr and keep running, and the daemon briefly reports
        ``Running=True``/``ExitCode=None`` around a real exit. The previous
        ``int(ExitCode or 0)`` read "not reported" as "exited 0", so such a run was
        recorded ``succeeded`` and the false success was cached and persisted.

        Re-inspect a bounded number of times to ride out the daemon race, then
        return ``None`` — indeterminate — which the caller records as a failure. The
        lingering process is killed by the per-execution process cleanup before any
        output is collected. A non-int code (a string, a bool) is not trusted either.
        """
        for attempt in range(_EXIT_CODE_INSPECTIONS):
            if attempt:
                remaining = check_deadline()
                pause = _EXIT_CODE_RETRY_SECONDS
                time.sleep(pause if remaining is None else min(pause, remaining))
            info = api.exec_inspect(exec_id)
            code = info.get("ExitCode") if isinstance(info, dict) else None
            if (
                isinstance(code, int)
                and not isinstance(code, bool)
                and not info.get("Running", False)
            ):
                return code
        return None

    @staticmethod
    def _collect_outputs(
        container: Any, output_dir: str, byte_budget: int, transfer: Transfer | None = None
    ) -> tuple[list[dict[str, object]], bool]:
        """Collect the run's output files under a hard byte budget.

        The previous ``b"".join(stream)`` read a tar of a model-controlled directory
        into memory in full before anything looked at its size, so the size of one
        chat turn's output was the size of the runner's memory footprint. Streaming
        with a budget bounds it. A file the budget cuts in half is DROPPED rather than
        delivered short — a truncated PNG or xlsx persisted as an artifact would be a
        silently corrupt deliverable — and the caller is told collection was partial.
        """
        # Serialise against the process-wide permit BEFORE the archive stream opens:
        # holding it only around the parse would leave the daemon's tar writer and
        # this side's buffers outside the bound, which is most of the peak.
        remaining = check_deadline()
        acquired = (
            _collection_permits.acquire(timeout=remaining)
            if remaining is not None
            else _collection_permits.acquire()
        )
        if not acquired:
            deadline = current_deadline.get()
            if deadline:
                deadline.expire()
            raise TimeoutError("output collection exceeded execution deadline")
        try:
            check_deadline()
            return DockerSandboxEngine._collect_outputs_unlocked(
                container, output_dir, byte_budget, transfer
            )
        finally:
            _collection_permits.release()

    @staticmethod
    def _collect_outputs_unlocked(
        container: Any, output_dir: str, byte_budget: int, transfer: Transfer | None = None
    ) -> tuple[list[dict[str, object]], bool]:
        try:
            stream, _ = container.get_archive(
                output_dir, **({"chunk_size": CHUNK} if transfer is not None else {})
            )
        except Exception:
            # Report this as PARTIAL, not clean. Returning ``False`` here claimed a
            # successful empty collection, so a transient daemon error (or model code
            # that removed its own output dir) surfaced as "succeeded, no artifacts"
            # with nothing anywhere saying output was lost.
            return [], True
        reader = _BudgetedReader(stream, byte_budget + (2 * 1024 * 1024 if transfer else 0))
        files: list[dict[str, object]] = []
        emitted: set[str] = set()
        truncated = False
        try:
            with tarfile.open(fileobj=reader, mode="r|") as tar:  # type: ignore[arg-type]
                for index, member in enumerate(tar):
                    # Python 3.12 retains each TarInfo, even in streaming mode.
                    if index == _MAX_ARCHIVE_ENTRIES:
                        truncated = True
                        break
                    path = PurePosixPath(member.name)
                    if (
                        path.is_absolute()
                        or ".." in path.parts
                        or "\\" in member.name
                        or any(ord(char) < 32 or ord(char) == 127 for char in member.name)
                    ):
                        truncated = True
                        continue
                    if member.isdir():
                        continue
                    filename = path.name
                    if (
                        member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                        or member.size < 0
                        or not filename
                        or len(filename.encode("utf-8", errors="surrogatepass")) > 255
                        or any(0xD800 <= ord(char) <= 0xDFFF for char in filename)
                        or filename.casefold() in emitted
                    ):
                        truncated = True
                        continue
                    # A member costs only ~1 KiB on the wire (512-byte header + one
                    # data block), so a BYTE budget alone admits tens of thousands of
                    # them — and every one becomes an object-store PUT, an artifacts
                    # row and an audit event downstream. Bound the COUNT too.
                    if len(emitted) >= _MAX_OUTPUT_MEMBERS or (
                        transfer and member.size > byte_budget
                    ):
                        truncated = True
                        break
                    extracted = tar.extractfile(member)
                    if extracted is None:
                        truncated = True
                        continue
                    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
                    if transfer is not None:
                        if not DockerSandboxEngine._spool_output(
                            transfer, extracted, filename, content_type, member.size
                        ):
                            truncated = True
                            break
                        emitted.add(filename.casefold())
                        byte_budget -= member.size
                        continue
                    data = extracted.read()
                    if len(data) != member.size:
                        truncated = True
                        break
                    emitted.add(filename.casefold())
                    files.append(
                        {
                            "filename": filename,
                            "content_type": content_type,
                            "data_b64": base64.b64encode(data).decode("ascii"),
                        }
                    )
        except (tarfile.TarError, EOFError, OSError):
            # A tar cut short by the budget raises where the next header should be;
            # the members already read whole are still good.
            truncated = True
        finally:
            # Release an early-stopped archive socket immediately. The deadline-aware
            # Docker client also interrupts a blocked read at the execution deadline.
            close = getattr(stream, "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    close()
        return files, truncated or reader.exhausted

    @staticmethod
    def _spool_output(
        transfer: Transfer, source: Any, filename: str, content_type: str, size: int
    ) -> bool:
        spool = tempfile.TemporaryFile()
        digest = hashlib.sha256()
        remaining = size
        try:
            while remaining:
                check_deadline()
                part = source.read(min(remaining, CHUNK))
                if not part:
                    return False
                digest.update(part)
                spool.write(part)
                remaining -= len(part)
            spool.seek(0)
            transfer.outputs.append(
                OutputFile(filename, content_type, size, digest.hexdigest(), spool)
            )
            return True
        finally:
            if not transfer.outputs or transfer.outputs[-1].body is not spool:
                spool.close()


__all__ = ["DockerSandboxEngine", "RunnerError", "SessionLocks"]
