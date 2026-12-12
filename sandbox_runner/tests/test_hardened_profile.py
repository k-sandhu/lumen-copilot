"""Exercise the strict profile through the runner using an in-memory daemon."""

from __future__ import annotations

import base64
import io
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from test_engine import _Api, _Client, _Container, _Containers

from lumen_sandbox_runner import hardened
from lumen_sandbox_runner.binary import InputFile, InputManifest, Transfer
from lumen_sandbox_runner.engine import DockerSandboxEngine, RunnerError
from lumen_sandbox_runner.models import EnsureSessionRequest, ExecuteRequest

IMAGE = "sandbox-exec@sha256:" + "a" * 64
IMAGE_ID = "sha256:" + "b" * 64


class HardenedContainers(_Containers):
    def create(self, image: str, **kwargs: object) -> _Container:
        value = super().run(image, **kwargs)
        value.name = str(kwargs.get("name", value.id))
        value.attrs["Image"] = image
        value.attrs["HostConfig"].update(
            {
                "NetworkMode": kwargs.get("network_mode"),
                "Privileged": kwargs.get("privileged", False),
                "CapDrop": kwargs.get("cap_drop"),
                "SecurityOpt": kwargs.get("security_opt"),
                "PidMode": "",
                "IpcMode": kwargs.get("ipc_mode", "private"),
                "Init": kwargs.get("init"),
            }
        )
        value.attrs["Config"].update(
            {
                "User": kwargs.get("user"),
                "Cmd": kwargs.get("command"),
                "Env": [f"{key}={item}" for key, item in kwargs["environment"].items()],
            }
        )
        value.attrs["Mounts"] = [
            {
                "Type": "volume",
                "Driver": "local",
                "Destination": mount["Target"],
                "Name": mount.get("Source", "anonymous"),
                "RW": not mount.get("ReadOnly", False),
            }
            for mount in kwargs.get("mounts", [])
        ]
        value.image = SimpleNamespace(id=IMAGE_ID, attrs={"RepoDigests": [IMAGE]})
        value.status = "created"
        return value

    def run(self, image: str, **kwargs: object) -> _Container:
        pytest.fail("the hardened profile must use create without the SDK's auto-pull path")


class Daemon(_Client):
    def __init__(self) -> None:
        super().__init__()
        self.containers = HardenedContainers()
        self.api = _Api(self.containers)
        self.inspection: dict[str, Any] = {
            "ID": "dedicated-fixture",
            "OSType": "linux",
            "Labels": ["lumen.sandbox.execution.host=true"],
            "Runtimes": {"runsc": {"path": "runsc"}},
            "MemoryLimit": True,
            "SwapLimit": True,
            "PidsLimit": True,
            "CpuCfsQuota": True,
        }
        self.images.present.add(IMAGE)
        self.image = SimpleNamespace(
            id=IMAGE_ID,
            attrs={"RepoDigests": [IMAGE], "Os": "linux", "Config": {"Env": [], "Volumes": {}}},
        )
        self.images.get = lambda name: self.image if name == IMAGE else None
        self.named_volumes: list[Any] = []
        self.volumes = SimpleNamespace(create=self._volume, list=self._list_volumes)

    def _volume(self, *, name, **kwargs):
        volume = SimpleNamespace(name=name, removed=False, attrs=kwargs)
        volume.remove = lambda **_: setattr(volume, "removed", True)
        self.named_volumes.append(volume)
        return volume

    def _list_volumes(self, *, filters):
        volumes = []
        for volume in self.named_volumes:
            labels = volume.attrs["labels"]
            if not volume.removed and all(
                key in labels and (not separator or labels[key] == value)
                for key, separator, value in (
                    label.partition("=") for label in filters.get("label", [])
                )
            ):
                volumes.append(volume)
        return volumes

    def info(self) -> dict[str, Any]:
        return deepcopy(self.inspection)


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Daemon:
    monkeypatch.setenv("SANDBOX_PROFILE", "hardened")
    monkeypatch.setenv("SANDBOX_RUNTIME", "runsc")
    monkeypatch.setenv("SANDBOX_IMAGE", IMAGE)
    monkeypatch.setenv("SANDBOX_EXECUTION_DAEMON_ID", "dedicated-fixture")
    monkeypatch.setenv("SANDBOX_DOCKER_HOST", "tcp://execution.fixture.test:2376")
    for role in ("CA", "CERT", "KEY"):
        path = tmp_path / role
        path.touch()
        monkeypatch.setenv(f"SANDBOX_DOCKER_{role}", str(path))
    return Daemon()


def session_request(**change: object) -> EnsureSessionRequest:
    return EnsureSessionRequest.model_validate(
        {
            "generation": 1,
            "profile": "hardened",
            "image": IMAGE,
            "container": {
                "runtime": "runsc",
                "cpus": 0.5,
                "memory_bytes": 64 * 1024 * 1024,
                "pids_limit": 40,
                "scratch_bytes": 8 * 1024 * 1024,
                "wall_clock_seconds": 2,
                "output_bytes_cap": 64 * 1024,
            },
            **change,
        }
    )


def execute_request(**change: object) -> ExecuteRequest:
    return ExecuteRequest.model_validate(
        {
            "generation": 1,
            "profile": "hardened",
            "execution_id": uuid4(),
            "container": session_request().container.model_dump(),
            "code": "print('bounded synthetic result')",
            **change,
        }
    )


def test_hardened_runner_refuses_a_compatibility_request(daemon: Daemon) -> None:
    engine = DockerSandboxEngine(daemon)
    with pytest.raises(RunnerError, match="profile"):
        engine.ensure(
            uuid4(), EnsureSessionRequest(generation=1, image=IMAGE, container={"runtime": "runsc"})
        )
    assert not daemon.containers.run_kwargs


@pytest.mark.parametrize(
    "host", ["unix:///var/run/docker.sock", "tcp://localhost:2376", "tcp://127.0.0.1:2376"]
)
def test_hardened_profile_refuses_socket_or_loopback(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setenv("SANDBOX_DOCKER_HOST", host)
    with pytest.raises(RunnerError, match="enrolled remote daemon"):
        DockerSandboxEngine(daemon)


def test_hardened_client_uses_only_explicit_verified_mtls(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    tls: dict[str, object] = {}
    transport: dict[str, object] = {}

    def tls_config(**kwargs: object) -> object:
        tls.update(kwargs)
        return tls

    def docker_client(**kwargs: object) -> object:
        transport.update(kwargs)
        return daemon

    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.setattr(hardened, "TLSConfig", tls_config)
    monkeypatch.setattr(hardened, "DeadlineDockerClient", docker_client)
    assert DockerSandboxEngine().ready()["profile"] == "hardened"
    assert transport["base_url"] == "tcp://execution.fixture.test:2376"
    assert transport["tls"] == tls
    assert tls["verify"] is True
    assert len(tls["client_cert"]) == 2
    assert daemon.api.trust_env is False


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("ID", "another-host"),
        ("Labels", []),
        ("Runtimes", {"runc": {"path": "runc"}}),
        ("MemoryLimit", False),
        ("PidsLimit", False),
        ("CpuCfsQuota", False),
    ],
)
def test_readiness_rejects_wrong_host_or_missing_controls(
    daemon: Daemon, setting: str, value: object
) -> None:
    daemon.inspection[setting] = value
    engine = DockerSandboxEngine(daemon)
    with pytest.raises(RunnerError, match="hardened") as rejection:
        engine.ready()
    assert rejection.value.status_code == 503
    assert not daemon.containers.run_kwargs


def test_ready_requires_the_pinned_image_and_safe_metadata(daemon: Daemon) -> None:
    engine = DockerSandboxEngine(daemon)
    assert engine.ready() == {"status": "ready", "profile": "hardened"}
    daemon.image.attrs["Config"]["Env"] = ["UNREVIEWED_VALUE=fixture"]
    with pytest.raises(RunnerError, match="hardened"):
        engine.ready()
    assert not daemon.images.pulls


def test_analytical_input_uses_a_fresh_non_root_workload_and_readonly_mount(daemon: Daemon) -> None:
    engine = DockerSandboxEngine(daemon)
    session = uuid4()
    engine.ensure(session, session_request())
    data = b"fixture"
    transfer = Transfer(
        inputs=[
            InputFile(
                InputManifest(
                    ref_id=uuid4(),
                    revision_id=uuid4(),
                    dest_path="sample.csv",
                    size=len(data),
                    sha256="0" * 64,
                ),
                io.BytesIO(data),
            )
        ]
    )
    try:
        result = engine.execute_existing(session, execute_request(analytical=True), transfer)
    finally:
        transfer.close()
    assert result["status"] == "succeeded"
    reusable, staging, workload = daemon.containers.values
    assert reusable.python_calls == staging.python_calls == 0
    assert workload.python_calls == 1
    assert workload.attrs["Config"]["User"] == hardened.HARDENED_USER
    assert workload.attrs["HostConfig"]["NetworkMode"] == "none"
    inputs = next(
        mount for mount in workload.attrs["Mounts"] if mount["Destination"] == "/workspace/inputs"
    )
    assert inputs["RW"] is False
    assert inputs["Name"] == daemon.named_volumes[0].name
    assert staging.removed and workload.removed and daemon.named_volumes[0].removed
    assert not reusable.removed


@pytest.mark.parametrize("same_generation", [False, True])
def test_stop_finishes_while_analytical_attestation_is_stalled(
    daemon: Daemon,
    monkeypatch: pytest.MonkeyPatch,
    same_generation: bool,
) -> None:
    engine = DockerSandboxEngine(daemon)
    analytical, other = uuid4(), uuid4()
    engine.ensure(analytical, session_request())
    engine.ensure(other, session_request())
    entered = threading.Event()
    resume = threading.Event()
    original = engine._exec_checked

    def block_attestation(container: Any, command: list[str], **options: Any) -> None:
        if command[-1] == hardened.HARDENED_INPUTS_CHECK:
            entered.set()
            assert resume.wait(5)
        original(container, command, **options)

    monkeypatch.setattr(engine, "_exec_checked", block_attestation)
    with ThreadPoolExecutor(2) as pool:
        transfer = Transfer()
        running = pool.submit(
            engine.execute_existing,
            analytical,
            execute_request(analytical=True),
            transfer,
        )
        try:
            assert entered.wait(2)
            target = analytical if same_generation else other
            pool.submit(engine.close, target, 1).result(timeout=0.5)
        finally:
            resume.set()
        if same_generation:
            with pytest.raises((TimeoutError, RunnerError)):
                running.result(timeout=2)
            assert all(container.python_calls == 0 for container in daemon.containers.values)
        else:
            assert running.result(timeout=2)["status"] == "succeeded"
        assert all(volume.removed for volume in daemon.named_volumes)


def test_stop_reports_pending_when_analytical_create_can_finish_later(
    daemon: Daemon,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = DockerSandboxEngine(daemon)
    analytical, unrelated = uuid4(), uuid4()
    engine.ensure(analytical, session_request())
    engine.ensure(unrelated, session_request())
    entered = threading.Event()
    resume = threading.Event()
    create = daemon.volumes.create

    def delayed_create(**kwargs):
        entered.set()
        assert resume.wait(5)
        return create(**kwargs)

    monkeypatch.setattr(daemon.volumes, "create", delayed_create)
    with ThreadPoolExecutor(3) as pool:
        running = pool.submit(
            engine.execute_existing,
            analytical,
            execute_request(analytical=True),
            Transfer(),
        )
        try:
            assert entered.wait(2)
            with pytest.raises(RunnerError, match="cleanup pending") as pending:
                pool.submit(engine.close, analytical, 1).result(timeout=0.5)
            assert pending.value.status_code == 503
            pool.submit(engine.close, unrelated, 1).result(timeout=0.5)
            assert not daemon.named_volumes
        finally:
            resume.set()
        with pytest.raises((TimeoutError, RunnerError)):
            running.result(timeout=2)
    assert all(container.python_calls == 0 for container in daemon.containers.values)
    assert len(daemon.named_volumes) == 1 and daemon.named_volumes[0].removed
    engine.close(analytical, 1)


def test_stop_keeps_pending_if_create_finishes_after_its_sweep_snapshot(
    daemon: Daemon,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = DockerSandboxEngine(daemon)
    sandbox_id = uuid4()
    engine.ensure(sandbox_id, session_request())
    create_entered, finish_create = threading.Event(), threading.Event()
    cleanup_entered, finish_cleanup = threading.Event(), threading.Event()
    create_volume, list_volumes = daemon.volumes.create, daemon.volumes.list

    def delayed_create(**kwargs):
        create_entered.set()
        assert finish_create.wait(5)
        volume = create_volume(**kwargs)
        remove = volume.remove

        def delayed_cleanup():
            cleanup_entered.set()
            assert finish_cleanup.wait(5)
            remove()

        volume.remove = delayed_cleanup
        return volume

    def snapshot_then_allow_creation(**kwargs):
        snapshot = list_volumes(**kwargs)
        finish_create.set()
        assert cleanup_entered.wait(5)
        return snapshot

    monkeypatch.setattr(daemon.volumes, "create", delayed_create)
    monkeypatch.setattr(daemon.volumes, "list", snapshot_then_allow_creation)
    with ThreadPoolExecutor(2) as pool:
        running = pool.submit(
            engine.execute_existing,
            sandbox_id,
            execute_request(analytical=True),
            Transfer(),
        )
        try:
            assert create_entered.wait(2)
            with pytest.raises(RunnerError, match="cleanup pending"):
                pool.submit(engine.close, sandbox_id, 1).result(timeout=2)
            assert not daemon.named_volumes[0].removed
        finally:
            finish_create.set()
            finish_cleanup.set()
        with pytest.raises((TimeoutError, RunnerError)):
            running.result(timeout=2)
    engine.close(sandbox_id, 1)
    assert daemon.named_volumes[0].removed


@pytest.mark.parametrize("kind", ["volume", "container"])
def test_stop_requires_positive_reconciliation_after_lost_create_reply(
    daemon: Daemon,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    engine = DockerSandboxEngine(daemon)
    analytical, unrelated = uuid4(), uuid4()
    for session in (analytical, unrelated):
        engine.ensure(session, session_request())
    collection = daemon.volumes if kind == "volume" else daemon.containers
    original_create = collection.create
    submitted_args: list[object] = []
    submitted: dict[str, object] = {}

    def lose_reply(*args, **kwargs):
        submitted_args.extend(args)
        submitted.update(kwargs)
        raise TimeoutError("isolated daemon fixture lost reply")

    monkeypatch.setattr(collection, "create", lose_reply)
    with pytest.raises(TimeoutError):
        engine.execute_existing(analytical, execute_request(analytical=True), Transfer())
    for _ in range(2):
        with pytest.raises(RunnerError, match="cleanup pending") as pending:
            engine.close(analytical, 1)
        assert pending.value.status_code == 503
    with pytest.raises(RunnerError, match="cleanup pending"):
        engine.ensure(analytical, session_request())
    with pytest.raises(RunnerError, match="cleanup pending"):
        engine.execute_existing(analytical, execute_request())
    engine.close(unrelated, 1)
    # The original RPC can still become visible under the exact submitted name.
    late = original_create(*submitted_args, **submitted)
    engine.close(analytical, 1)
    assert late.removed
    assert all(container.python_calls == 0 for container in daemon.containers.values)


def test_launch_inspects_controls_and_packages_cannot_reach_the_resolver(daemon: Daemon) -> None:
    engine = DockerSandboxEngine(daemon)
    session = uuid4()
    engine.ensure(session, session_request())
    opts = daemon.containers.run_kwargs[0]
    assert opts["user"] == "1000:1000"
    assert opts["network_mode"] == "none"
    assert opts["read_only"] is True
    assert opts["runtime"] == "runsc"
    assert opts["privileged"] is False
    assert opts["cap_drop"] == ["ALL"]
    assert opts["volumes"] is None
    assert len(opts["mounts"]) == 1
    assert opts["init"] is False
    with pytest.raises(RunnerError, match="package"):
        engine.execute_existing(session, execute_request(packages=["sample-package"]))
    assert daemon.containers.values[0].python_calls == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [("PidsLimit", 0), ("Runtime", "runc"), ("ReadonlyRootfs", False), ("NetworkMode", "bridge")],
)
def test_actual_runtime_and_bounds_are_rechecked_before_execution(
    daemon: Daemon, field: str, value: object
) -> None:
    engine = DockerSandboxEngine(daemon)
    session = uuid4()
    engine.ensure(session, session_request())
    container = daemon.containers.values[0]
    container.attrs["HostConfig"][field] = value
    with pytest.raises(RunnerError, match="hardened"):
        engine.execute_existing(session, execute_request())
    assert container.python_calls == 0
    assert container.removed_volumes


def test_hardened_staging_and_output_round_trip(daemon: Daemon) -> None:
    engine = DockerSandboxEngine(daemon)
    session = uuid4()
    engine.ensure(session, session_request())
    container = daemon.containers.values[0]
    tar_members: dict[str, tarfile.TarInfo] = {}
    staged: dict[str, bytes] = {}
    original_put = container.put_archive

    def record(path: str, data: bytes) -> bool:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
            for item in archive:
                tar_members[item.name] = item
                if item.isfile():
                    content = archive.extractfile(item)
                    assert content is not None
                    staged[item.name] = content.read()
        return original_put(path, data)

    container.put_archive = record
    container.output_files = [("result.txt", 5)]
    request = execute_request(
        inputs=[{"ref_id": uuid4(), "dest_path": "sample.txt", "data_b64": "aGVsbG8="}]
    )
    result = engine.execute_existing(session, request)
    assert result["status"] == "succeeded", result
    assert staged["inputs/sample.txt"] == b"hello"
    staged_input = tar_members["inputs/sample.txt"]
    assert (staged_input.uid, staged_input.mode) == (0, 0o444)
    assert tar_members[f".lumen/runs/{request.execution_id}/output"].uid == 1000
    assert base64.b64decode(result["output_files"][0]["data_b64"]) == b"zzzzz"


def test_startup_recovers_owned_hardened_workspaces_only(daemon: Daemon) -> None:
    old = DockerSandboxEngine(daemon)
    session = uuid4()
    old.ensure(session, session_request())
    orphan = daemon.containers.values[0]
    outside = _Container({"lumen.sandbox.managed": "true"}, [])
    daemon.containers.values.append(outside)
    replacement = DockerSandboxEngine(daemon)
    assert replacement.recover_hardened_sessions() == 1
    assert orphan.removed_volumes
    assert not outside.removed
    assert replacement.recover_hardened_sessions() == 0


def test_expired_execution_and_repeated_cleanup_remove_the_workspace(daemon: Daemon) -> None:
    engine = DockerSandboxEngine(daemon)
    session = uuid4()
    engine.ensure(session, session_request())
    container = daemon.containers.values[0]
    request = execute_request(deadline_unix=time.time() - 1)
    result = engine.execute_existing(session, request)
    assert result["termination_reason"] == "sandbox_limit_wall_clock"
    assert container.python_calls == 0
    assert container.removed_volumes
    daemon.inspection["Runtimes"] = {}
    engine.cancel(session, request.generation, request.execution_id)
    engine.cancel(session, request.generation, request.execution_id)
