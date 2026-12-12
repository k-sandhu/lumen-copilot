"""Exercise the same two-mount shape on a disposable local Docker workload."""

from __future__ import annotations

import hashlib
import io
import os
from contextlib import ExitStack
from uuid import uuid4

import docker
import pytest
from docker.errors import NotFound

from lumen_sandbox_runner.binary import InputFile, InputManifest, Transfer
from lumen_sandbox_runner.engine import DockerSandboxEngine, _input_mount, _workspace_volume
from lumen_sandbox_runner.hardened import (
    HARDENED_IDLE_COMMAND,
    HARDENED_INPUTS_CHECK,
    HARDENED_USER,
)


@pytest.mark.skipif(
    os.environ.get("LC1060_LIVE_DOCKER_MOUNT") != "1",
    reason="requires disposable local Docker fixtures",
)
def test_read_only_mount_rejects_write_and_permission_change() -> None:
    assert os.environ.get("DOCKER_HOST") in {None, "unix:///var/run/docker.sock"}
    client = docker.from_env()
    image = client.images.get("lumen-sandbox-exec:0.1.1")
    name = f"lumen-1060-ro-fixture-{uuid4()}"
    data = b"fixture,value\nsynthetic,12\n"
    flags = {
        "command": HARDENED_IDLE_COMMAND,
        "network_mode": "none",
        "read_only": True,
        "user": HARDENED_USER,
        "runtime": "runc",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "mem_limit": 64 * 1024 * 1024,
        "pids_limit": 24,
        "labels": {"lumen.fixture": name},
    }
    try:
        with ExitStack() as cleanup:
            volume = client.volumes.create(
                name=name,
                driver="local",
                driver_opts={
                    "type": "tmpfs",
                    "device": "tmpfs",
                    "o": "size=1048576,nosuid,nodev,noexec,mode=0755",
                },
                labels={"lumen.fixture": name},
            )
            cleanup.callback(volume.remove)
            staging = client.containers.create(
                image.id,
                name=f"{name}-stage",
                mounts=[_input_mount(name, readonly=False)],
                **flags,
            )
            cleanup.callback(DockerSandboxEngine._remove, staging)
            staging.start()
            transfer = Transfer(
                inputs=[
                    InputFile(
                        InputManifest(
                            ref_id=uuid4(),
                            revision_id=uuid4(),
                            dest_path="fixture.csv",
                            size=len(data),
                            sha256=hashlib.sha256(data).hexdigest(),
                        ),
                        io.BytesIO(data),
                    )
                ]
            )
            cleanup.callback(transfer.close)
            DockerSandboxEngine._stage_binary_files(staging, transfer, "/lumen-inputs")
            workload = client.containers.create(
                image.id,
                name=f"{name}-workload",
                mounts=[
                    _workspace_volume(8 * 1024 * 1024, hardened=True),
                    _input_mount(name, readonly=True),
                ],
                **flags,
            )
            cleanup.callback(DockerSandboxEngine._remove, workload)
            workload.start()
            DockerSandboxEngine._remove(staging)
            workload.reload()
            assert workload.attrs["HostConfig"]["NetworkMode"] == "none"
            assert next(m for m in workload.attrs["Mounts"] if m["Name"] == name)["RW"] is False
            uid_mount = workload.exec_run(["python3", "-I", "-S", "-c", HARDENED_INPUTS_CHECK])
            assert uid_mount.exit_code == 0
            readback = workload.exec_run(["cat", "/workspace/inputs/fixture.csv"])
            assert readback.exit_code == 0 and readback.output == data
            test_write = """
import errno
from pathlib import Path
path = Path('/workspace/inputs/fixture.csv')
for change in (lambda: path.write_text('changed'), lambda: path.chmod(0o600)):
    try:
        change()
    except OSError as exc:
        assert exc.errno in {errno.EROFS, errno.EACCES, errno.EPERM}
    else:
        raise AssertionError('read-only input changed')
"""
            assert workload.exec_run(["python3", "-I", "-S", "-c", test_write]).exit_code == 0
        assert not client.containers.list(all=True, filters={"label": f"lumen.fixture={name}"})
        with pytest.raises(NotFound):
            client.volumes.get(name)
    finally:
        client.close()
