"""Opt-in loopback and real Docker evidence for the private binary transport."""

from __future__ import annotations

import hashlib
import os
import tempfile
import tracemalloc
from uuid import uuid4

import httpx
import pytest

from app.domain.entities import CodeRunStatus
from app.sandbox.runner import RUNNER_TOKEN_HEADER, HttpSandboxRunner
from app.sandbox.spec import RunSpec, SandboxSessionSpec, StagedInput
from app.storage.file_data import FileData
from app.storage.object_store import ObjectStore, aclose_object_store_clients
from tests._sandbox_helpers import sandbox_settings

_RUNNER = "http://127.0.0.1:47156"
_AUDITED_FIXTURE_IMAGE = "lumen-sandbox-exec:0.1.1"
_MIB = 1024 * 1024


@pytest.mark.skipif(
    "LC1060_LIVE_RUNNER_TOKEN" not in os.environ,
    reason="requires a dedicated local Docker runner on port 47156",
)
async def test_live_binary_roundtrip_bounds_worker_allocations_and_discards_oversize() -> None:
    token = os.environ["LC1060_LIVE_RUNNER_TOKEN"]
    runner = HttpSandboxRunner(_RUNNER, token=token)
    session = SandboxSessionSpec(
        sandbox_session_id=uuid4(),
        generation=1,
        image=_AUDITED_FIXTURE_IMAGE,
        runtime="runc",
        scratch_bytes=80 * _MIB,
        memory_bytes=256 * _MIB,
        cpus=1.0,
        pids_limit=64,
        wall_clock_seconds=90,
        output_bytes_cap=32 * _MIB,
    )
    code = """
import os, shutil, sys
shutil.copyfile('/workspace/inputs/synthetic.csv', os.environ['LUMEN_OUTPUT_DIR'] + '/result.csv')
print(sys.flags.isolated)
"""
    chunk = b"42,fixture,11.25\n" * 2048
    repetitions = 30 * _MIB // len(chunk)
    length = repetitions * len(chunk)
    checksum = hashlib.sha256()
    tracemalloc.start()
    try:
        with tempfile.TemporaryFile() as source:
            for _ in range(repetitions):
                checksum.update(chunk)
                source.write(chunk)
            run = RunSpec(
                code=code,
                inputs=(
                    StagedInput(
                        uuid4(),
                        "synthetic.csv",
                        FileData(length, checksum.hexdigest(), source),
                        revision_id=uuid4(),
                        content_type="text/csv",
                    ),
                ),
            )
            result = await runner.execute(session, run)
            try:
                assert result.status is CodeRunStatus.SUCCEEDED, result.termination_reason
                assert result.stdout.strip() == "1"
                assert result.output_collection_incomplete is False
                [file] = result.output_files
                assert file.filename == "result.csv"
                assert isinstance(file.data, FileData) and file.data.size_bytes == length
                assert (
                    hashlib.file_digest(file.data.body, "sha256").hexdigest()
                    == checksum.hexdigest()
                )
            finally:
                result.close_outputs()
        rejected = await runner.execute(
            session,
            RunSpec(
                code="""
import os
with open(os.environ['LUMEN_OUTPUT_DIR'] + '/large.csv', 'wb') as output:
    output.truncate(34 * 1024 * 1024)
"""
            ),
        )
        try:
            assert rejected.output_collection_incomplete is True
            assert not rejected.output_files
        finally:
            rejected.close_outputs()
        peak = tracemalloc.get_traced_memory()[1]
        print(f"verified bytes={length}; backend traced peak={peak}")
        assert peak < 10 * _MIB
    finally:
        tracemalloc.stop()
        await runner.close_session(session)
        async with httpx.AsyncClient(base_url=_RUNNER, trust_env=False) as client:
            reply = await client.get(
                f"/sessions/{session.sandbox_session_id}",
                headers={RUNNER_TOKEN_HEADER: token},
            )
        assert reply.status_code == 404


@pytest.mark.skipif(
    "LC1060_LIVE_MINIO_SECRET" not in os.environ,
    reason="requires an isolated test MinIO listener on port 47157",
)
async def test_live_sandbox_file_backed_output_round_trips_through_minio() -> None:
    endpoint = "http://127.0.0.1:47157"
    settings = sandbox_settings(
        S3_ENDPOINT_URL=endpoint,
        S3_ACCESS_KEY="lc1060local",
        S3_SECRET_KEY=os.environ["LC1060_LIVE_MINIO_SECRET"],
        S3_BUCKET="lc1060-synthetic",
        S3_CORS_MANAGED_EXTERNALLY=True,
        S3_INCOMPLETE_MULTIPART_CLEANUP_MANAGED_EXTERNALLY=True,
        MAX_ARTIFACT_BYTES=32 * _MIB,
    )
    store = ObjectStore(settings)
    try:
        await store.ensure_bucket()
        tenant = str(uuid4())
        with tempfile.TemporaryFile() as body:
            chunk = b"42,fixture,11.25\n" * 2048
            expected = hashlib.sha256()
            for _ in range(30 * _MIB // len(chunk)):
                body.write(chunk)
                expected.update(chunk)
            file = FileData(body.tell(), expected.hexdigest(), body)
            tracemalloc.start()
            try:
                artifact = await store.put_artifact(tenant, file, "text/csv", "fixture.csv")
                upload_peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            try:
                assert artifact.size_bytes == file.size_bytes and artifact.sha256 == file.sha256
                link = await store.presign_get_artifact(tenant, artifact.key)
                async with httpx.AsyncClient(trust_env=False) as client:
                    size = 0
                    readback = hashlib.sha256()
                    async with client.stream("GET", link) as response:
                        assert response.status_code == 200
                        async for part in response.aiter_bytes(65536):
                            size += len(part)
                            readback.update(part)
                    assert size == file.size_bytes and readback.hexdigest() == file.sha256
                print(f"MinIO verified bytes={size}; upload traced peak={upload_peak}")
                assert upload_peak < 10 * _MIB
            finally:
                await store.delete_artifact(tenant, artifact.key)
            async with httpx.AsyncClient(trust_env=False) as client:
                assert (await client.get(link)).status_code == 404
    finally:
        await aclose_object_store_clients()
