"""Reusable sandbox runner boundary and HTTP client (ADR-0020, issue #457)."""

from __future__ import annotations

import asyncio
import base64
import binascii
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Protocol
from uuid import UUID

import httpx

from app.core.errors import DependencyError
from app.core.logging import get_logger
from app.domain.code_execution import (
    SANDBOX_REASON_RUNNER_ERROR,
    SANDBOX_REASON_RUNNER_REJECTED,
    SANDBOX_REASON_RUNNER_UNAUTHORIZED,
    SANDBOX_REASON_RUNNER_UNAVAILABLE,
)
from app.domain.entities import CodeRunStatus, ResourceUsage
from app.sandbox.binary_transfer import (
    CHUNK,
    MAX_OUTPUT,
    MEDIA_TYPE,
    InvalidTransfer,
    read_result,
    request_bytes,
    request_header,
)
from app.sandbox.spec import OutputFile, RunResult, RunSpec, SandboxSessionSpec

#: Mirrors `lumen_sandbox_runner.auth.TOKEN_HEADER`. Deliberately not
#: `Authorization`: this is a service-to-service shared secret on an internal
#: network, not a user credential, so nothing downstream should treat it as a bearer
#: token to helpfully forward elsewhere.
RUNNER_TOKEN_HEADER = "X-Lumen-Runner-Token"
_MAX_OUTPUT_FILES = 64
_MAX_LEGACY_FILE_BYTES = 2 * 1024 * 1024
_MAX_CONTROL_RESPONSE = 4 * 1024 * 1024
_transfer_slots = threading.BoundedSemaphore(4)

log = get_logger(__name__)


class SandboxRunnerUnavailable(DependencyError):
    """Nothing answered: a refused connection, a DNS failure, a transport fault.

    The ONLY case that is honestly "unreachable" — the one an operator fixes by
    starting the service.
    """

    code = "sandbox_runner_unavailable"
    sandbox_reason = SANDBOX_REASON_RUNNER_UNAVAILABLE


class SandboxRunnerUnauthorized(DependencyError):
    """The runner answered 401: the shared secret is missing or wrong (#508).

    Its own type, not a :class:`SandboxRunnerRejected`, because the remedy shares
    nothing with that one. A rejection means the runner examined a well-formed,
    authenticated request and declined it — an unresolvable package, a stale
    generation — so the operator reads the runner's log. A 401 means the request
    never got that far: the service is up, reachable and working, and only the
    credential is wrong. Collapsing the two would send an operator hunting a package
    failure that never happened.
    """

    code = "sandbox_runner_unauthorized"
    sandbox_reason = SANDBOX_REASON_RUNNER_UNAUTHORIZED


class SandboxRunnerRejected(DependencyError):
    """The runner answered and REFUSED the request (4xx) — so it is up (issue #502).

    A package it could not resolve or download (422), a rejected staged-input path
    (422), a session generation it no longer holds (409/404). Reporting these as
    "the runner is unreachable" sent an operator to check a service that was
    answering every request correctly.

    Still a :class:`~app.core.errors.DependencyError` (→ 503) rather than a 422,
    because the HTTP caller of the lifecycle endpoints sent a perfectly valid
    request — it is the *downstream* service that refused, and the sandbox
    endpoints' declared responses are 404/409/503. The distinction this class
    exists for is ``sandbox_reason``, which is internal.

    The runner's own sentence is deliberately NOT carried into ``detail``: it names
    host-side facts ("the execution image is not present on the host daemon") and
    this error renders into an HTTP problem body on the lifecycle endpoints. It is
    logged instead.
    """

    code = "sandbox_runner_rejected"
    sandbox_reason = SANDBOX_REASON_RUNNER_REJECTED


class SandboxRunnerFailed(DependencyError):
    """The runner answered with an internal error (5xx) — reachable, but broken.

    Distinct from :class:`SandboxRunnerUnavailable` because the remedy differs: the
    service is up, so the next place to look is its own log and the execution image
    on the host daemon, not whether the container is running.
    """

    code = "sandbox_runner_error"
    sandbox_reason = SANDBOX_REASON_RUNNER_ERROR


#: How much of the runner's own refusal sentence to put in the operator log. It is
#: runner-authored, never model-authored, but a bound keeps one log line bounded.
_RUNNER_DETAIL_BUDGET = 300


@dataclass(frozen=True, slots=True)
class ContainerFlags:
    """Concrete isolation flags for a long-lived root-capable session container."""

    network_mode: str = "none"
    binds: tuple[str, ...] = ()
    read_only_rootfs: bool = False
    user: str = "0:0"
    cap_drop: tuple[str, ...] = ("ALL",)
    security_opt: tuple[str, ...] = ("no-new-privileges:true",)
    runtime: str = "runc"
    # ADR-0029 (Proposed) turns the session bounds on by default; they stay ``None``
    # only under the ``SANDBOX_SESSION_LIMITS_ENABLED=false`` opt-out. The runner's
    # wire schema accepts a positive value and applies the engine flag.
    cpus: float | None = None
    memory_bytes: int | None = None
    pids_limit: int | None = None
    wall_clock_seconds: int | None = None
    scratch_bytes: int | None = None
    # The exception, and it is not about the run: collected output is read into the
    # RUNNER's memory, and the runner is the only Docker-socket holder, so unbounded
    # collection made one chat turn able to take code execution down for every tenant.
    output_bytes_cap: int | None = None


def build_container_flags(spec: SandboxSessionSpec) -> ContainerFlags:
    """Return the fixed contained-root posture for a reusable session.

    Everything that makes the container contained — no network, no binds, all
    capabilities dropped, no-new-privileges — is fixed here and cannot be widened by a
    caller. Only the *narrowing* values ride on the spec: the output-collection budget
    and, when a deploy opts in, the cpu/memory/PID bounds.
    """
    return ContainerFlags(
        read_only_rootfs=spec.scratch_bytes is not None,
        runtime=spec.runtime,
        output_bytes_cap=spec.output_bytes_cap,
        cpus=spec.cpus,
        memory_bytes=spec.memory_bytes,
        pids_limit=spec.pids_limit,
        wall_clock_seconds=spec.wall_clock_seconds,
        scratch_bytes=spec.scratch_bytes,
    )


class SandboxRunner(Protocol):
    """Domain-only boundary implemented by the dedicated runner HTTP service."""

    async def ensure_session(self, session: SandboxSessionSpec) -> None: ...

    async def execute(self, session: SandboxSessionSpec, run: RunSpec) -> RunResult: ...

    async def reset_session(
        self, previous: SandboxSessionSpec, replacement: SandboxSessionSpec
    ) -> None: ...

    async def close_session(self, session: SandboxSessionSpec) -> None: ...

    async def cancel(self, session: SandboxSessionSpec, execution_id: UUID) -> None: ...


def _map_status(raw: object) -> CodeRunStatus:
    """Unknown/malformed runner status fails closed."""
    try:
        return CodeRunStatus(str(raw))
    except ValueError:
        return CodeRunStatus.FAILED


#: Grace beyond a run's wall clock for package install + output collection
#: before the HTTP read itself gives up (#589). The runner enforces the
#: deadline by destroying the container; this only bounds a wedged runner.
_EXECUTE_READ_GRACE_SECONDS = 300.0


class HttpSandboxRunner:
    """Wall-clock-bounded client for the internal reusable-session runner API."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str = "",
        connect_timeout_seconds: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        legacy_wire: bool = False,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._connect_timeout = connect_timeout_seconds
        self._transport = transport
        self._legacy_wire = legacy_wire

    def _client(self, *, read_timeout: float = 60.0) -> httpx.AsyncClient:
        # Bounded (#589): lifecycle calls get a short read timeout; an
        # execution gets its wall clock plus grace for install/collection.
        # The runner destroys the container at the wall-clock deadline, so
        # this timeout only fires when the RUNNER itself is wedged. A
        # Legacy specs also receive a finite fallback read timeout.
        timeout = httpx.Timeout(
            connect=self._connect_timeout,
            read=read_timeout,
            write=60.0,
            pool=self._connect_timeout,
        )
        return httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout,
            transport=self._transport,
            trust_env=False,
            follow_redirects=False,
            # The runner holds the Docker socket and authenticates every capability
            # endpoint (#508). Set on the CLIENT rather than per call site so a new
            # request cannot forget it.
            headers={
                "Accept-Encoding": "identity",
                **({RUNNER_TOKEN_HEADER: self._token} if self._token else {}),
            },
        )

    async def ensure_session(self, session: SandboxSessionSpec) -> None:
        await self._request(
            "PUT", f"/sessions/{session.sandbox_session_id}", json=self._session_wire(session)
        )

    async def execute(self, session: SandboxSessionSpec, run: RunSpec) -> RunResult:
        if run.analytical and (self._legacy_wire or session.profile != "hardened"):
            raise SandboxRunnerRejected("analytical sandbox requires hardened binary execution")
        wall_clock = run.wall_clock_seconds or session.wall_clock_seconds or 30
        selected_runtime_profile = run.runtime_profile or session.runtime_profile
        wire: dict[str, object] = {
            "generation": session.generation,
            **(
                {"profile": session.profile, "container": self._session_wire(session)["container"]}
                if session.profile == "hardened"
                else {}
            ),
            **(
                {"runtime_profile": selected_runtime_profile}
                if selected_runtime_profile and selected_runtime_profile != "base"
                else {}
            ),
            "execution_id": str(run.execution_id),
            "code": run.code,
            "wall_clock_seconds": run.wall_clock_seconds,
            "deadline_unix": time.time() + wall_clock,
            "packages": list(run.packages),
            "denied_packages": list(run.denied_packages),
            "env": dict(run.env),
        }
        if not self._legacy_wire:
            if run.analytical:
                wire["analytical"] = True
            return await self._execute_binary(session, run, wire, wall_clock)
        if sum(len(value.data) for value in run.inputs) > _MAX_LEGACY_FILE_BYTES:
            raise SandboxRunnerRejected("legacy sandbox inputs exceed the transfer budget")
        legacy_inputs = []
        for value in run.inputs:
            if not isinstance(value.data, bytes):
                raise SandboxRunnerRejected("file-backed sandbox inputs require binary transfer")
            legacy_inputs.append(
                {
                    "ref_id": str(value.ref_id),
                    "dest_path": value.dest_path,
                    "data_b64": _b64(value.data),
                    "read_only": value.read_only,
                }
            )
        await self.ensure_session(session)
        response = await self._request(
            "POST",
            f"/sessions/{session.sandbox_session_id}/executions",
            read_timeout=float(wall_clock) + _EXECUTE_READ_GRACE_SECONDS,
            json={**wire, "inputs": legacy_inputs},
        )
        try:
            body = response.json()
        except ValueError as exc:
            raise SandboxRunnerFailed("sandbox runner returned an invalid result") from exc
        if not isinstance(body, dict):
            raise DependencyError(
                "sandbox runner returned an invalid result",
                code="sandbox_runner_invalid_response",
            )
        return self._from_wire(body, _map_status(body.get("status")))

    async def _execute_binary(
        self, session: SandboxSessionSpec, run: RunSpec, wire: dict[str, object], wall_clock: int
    ) -> RunResult:
        try:
            header = request_header(wire, run.inputs)
        except (ValueError, TypeError) as exc:
            raise SandboxRunnerRejected("sandbox input transfer was rejected") from exc
        if not _transfer_slots.acquire(blocking=False):
            raise SandboxRunnerUnavailable("sandbox transfer capacity unavailable")
        released = False

        def release() -> None:
            nonlocal released
            if not released:
                released = True
                _transfer_slots.release()

        retained = False
        outputs: tuple[OutputFile, ...] = ()
        try:
            async with asyncio.timeout(wall_clock + 5):
                await self.ensure_session(session)
                async with (
                    self._client(read_timeout=wall_clock + 5) as client,
                    client.stream(
                        "POST",
                        f"/sessions/{session.sandbox_session_id}/binary-executions",
                        headers={"Content-Type": MEDIA_TYPE, "Accept": MEDIA_TYPE},
                        content=request_bytes(header, run.inputs),
                    ) as response,
                ):
                    if not response.is_success:
                        if response.status_code == 401:
                            raise SandboxRunnerUnauthorized(
                                "the sandbox runner rejected our credential"
                            )
                        if response.is_client_error:
                            raise SandboxRunnerRejected(
                                "the sandbox runner refused the binary execution"
                            )
                        raise SandboxRunnerFailed("the sandbox runner failed the binary execution")
                    if (
                        response.headers.get("content-type") != MEDIA_TYPE
                        or response.headers.get("content-encoding", "identity") != "identity"
                    ):
                        raise InvalidTransfer("invalid sandbox transfer media")
                    result, outputs = await read_result(
                        response.aiter_bytes(CHUNK),
                        session_id=session.sandbox_session_id,
                        generation=session.generation,
                        execution_id=run.execution_id,
                        output_limit=session.output_bytes_cap or MAX_OUTPUT,
                    )
                parsed = self._from_wire(
                    {**result, "output_files": []}, _map_status(result.get("status"))
                )
                value = replace(
                    parsed, output_files=outputs, release_output_slot=release if outputs else None
                )
                retained = bool(outputs)
                return value
        except (TimeoutError, httpx.HTTPError) as exc:
            raise SandboxRunnerUnavailable("sandbox runner binary transfer unavailable") from exc
        except (ValueError, OSError) as exc:
            raise SandboxRunnerFailed("sandbox runner returned an invalid binary transfer") from exc
        finally:
            if not retained:
                for output in outputs:
                    if not isinstance(output.data, bytes):
                        output.data.body.close()
                release()

    async def reset_session(
        self, previous: SandboxSessionSpec, replacement: SandboxSessionSpec
    ) -> None:
        await self.close_session(previous)
        await self.ensure_session(replacement)

    async def close_session(self, session: SandboxSessionSpec) -> None:
        await self._request(
            "DELETE",
            f"/sessions/{session.sandbox_session_id}",
            params={"generation": session.generation},
        )

    async def cancel(self, session: SandboxSessionSpec, execution_id: UUID) -> None:
        await self._request(
            "POST",
            f"/sessions/{session.sandbox_session_id}/cancel",
            json={"generation": session.generation, "execution_id": str(execution_id)},
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, object] | None = None,
        params: Mapping[str, str | int] | None = None,
        read_timeout: float = 60.0,
    ) -> httpx.Response:
        try:
            async with (
                self._client(read_timeout=read_timeout) as client,
                client.stream(method, path, json=json, params=params) as streamed,
            ):
                if streamed.headers.get("content-encoding", "identity") != "identity":
                    raise SandboxRunnerFailed("sandbox runner response encoding was invalid")
                content = bytearray()
                async for chunk in streamed.aiter_bytes(CHUNK):
                    if len(content) + len(chunk) > _MAX_CONTROL_RESPONSE:
                        raise SandboxRunnerFailed("sandbox runner response exceeded its budget")
                    content.extend(chunk)
                response = httpx.Response(streamed.status_code, content=bytes(content))
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            # Nothing answered. This — and only this — is "unreachable" (#502).
            raise SandboxRunnerUnavailable("sandbox runner unavailable") from exc
        if response.is_success:
            return response
        # The runner ANSWERED. Preserve which way it said no, or the one failure an
        # operator can act on directly becomes indistinguishable from a bad package.
        detail = self._answer_detail(response)
        log.warning(
            "sandbox.runner_refused",
            method=method,
            path=path,
            status_code=response.status_code,
            # Runner-authored (its RunnerError text), never model-authored, and this
            # is the operator surface — so the specific sentence lives here.
            runner_detail=detail,
        )
        if response.status_code == 401:
            raise SandboxRunnerUnauthorized("the sandbox runner rejected our credential")
        if response.is_client_error:
            raise SandboxRunnerRejected("the sandbox runner refused the request")
        raise SandboxRunnerFailed("the sandbox runner failed the request")

    @staticmethod
    def _answer_detail(response: httpx.Response) -> str:
        """The runner's own refusal sentence, bounded — for the operator log only."""
        try:
            body = response.json()
        except ValueError:
            body = None
        raw = body.get("detail") if isinstance(body, dict) else None
        return str(raw if raw is not None else response.text)[:_RUNNER_DETAIL_BUDGET]

    @staticmethod
    def _session_wire(session: SandboxSessionSpec) -> dict[str, object]:
        flags = build_container_flags(session)
        return {
            "generation": session.generation,
            **({"profile": session.profile} if session.profile == "hardened" else {}),
            **(
                {"runtime_profile": session.runtime_profile}
                if session.runtime_profile != "base"
                else {}
            ),
            "image": session.image,
            "env": dict(session.env),
            "container": {
                "network_mode": flags.network_mode,
                "binds": list(flags.binds),
                "read_only_rootfs": flags.read_only_rootfs,
                "user": flags.user,
                "cap_drop": list(flags.cap_drop),
                "security_opt": list(flags.security_opt),
                "runtime": flags.runtime,
                "cpus": flags.cpus,
                "memory_bytes": flags.memory_bytes,
                "pids_limit": flags.pids_limit,
                "wall_clock_seconds": flags.wall_clock_seconds,
                "scratch_bytes": flags.scratch_bytes,
                "output_bytes_cap": flags.output_bytes_cap,
            },
        }

    @staticmethod
    def _from_wire(body: dict[str, object], status: CodeRunStatus) -> RunResult:
        raw_files = body.get("output_files")
        flag = body.get("output_collection_incomplete")
        incomplete = flag if isinstance(flag, bool) else None
        if flag is not None and not isinstance(flag, bool):
            incomplete = True
        output_files: list[OutputFile] = []
        if isinstance(raw_files, list):
            if len(raw_files) > _MAX_OUTPUT_FILES:
                incomplete = True
            budget = _MAX_LEGACY_FILE_BYTES
            for value in raw_files[:_MAX_OUTPUT_FILES]:
                if not isinstance(value, dict):
                    incomplete = True
                    continue
                filename = value.get("filename")
                media = value.get("content_type", "application/octet-stream")
                data = value.get("data_b64")
                if not all(isinstance(member, str) for member in (filename, media, data)):
                    incomplete = True
                    continue
                try:
                    payload = base64.b64decode(str(data), validate=True)
                    if len(payload) > budget:
                        incomplete = True
                        break
                    output_files.append(OutputFile(str(filename), str(media), payload))
                    budget -= len(payload)
                except (ValueError, binascii.Error):
                    incomplete = True
        elif incomplete is not None or "output_files" in body:
            incomplete = True
        raw_exit = body.get("exit_code")
        raw_duration = body.get("duration_ms")
        raw_digest = body.get("image_digest")
        raw_runtime_profile = body.get("runtime_profile")
        raw_manifest_sha256 = body.get("runtime_profile_manifest_sha256")
        return RunResult(
            status=status,
            exit_code=raw_exit if isinstance(raw_exit, int) else None,
            stdout=str(body.get("stdout", "")),
            stderr=str(body.get("stderr", "")),
            duration_ms=raw_duration if isinstance(raw_duration, int) else 0,
            output_files=tuple(output_files),
            output_collection_incomplete=incomplete,
            image_digest=raw_digest if isinstance(raw_digest, str) else None,
            runtime_profile=(raw_runtime_profile if isinstance(raw_runtime_profile, str) else None),
            runtime_profile_manifest_sha256=(
                raw_manifest_sha256 if isinstance(raw_manifest_sha256, str) else None
            ),
            resolved_packages=_resolved_packages(body.get("resolved_packages")),
            resource_usage=ResourceUsage.from_dict(body.get("resource_usage")),
            termination_reason=(
                str(body["termination_reason"])
                if isinstance(body.get("termination_reason"), str)
                else None
            ),
        )


def _resolved_packages(raw: object) -> tuple[dict[str, str], ...]:
    """The runner's install manifest, defensively parsed (#509).

    Shape-checked rather than trusted: this is the audit record of what a run
    installed, and a malformed entry silently becoming `{}` would make the trail
    quietly wrong — which is worse than it being absent. Unknown keys are dropped so a
    future runner field cannot widen what is persisted without a deliberate change
    here.
    """
    if not isinstance(raw, list):
        return ()
    out: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            continue
        out.append(
            {
                "name": name,
                "version": str(entry.get("version") or ""),
                "sha256": str(entry.get("sha256") or ""),
            }
        )
    return tuple(out)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


__all__ = [
    "ContainerFlags",
    "HttpSandboxRunner",
    "SandboxRunner",
    "SandboxRunnerFailed",
    "SandboxRunnerRejected",
    "SandboxRunnerUnavailable",
    "build_container_flags",
]
