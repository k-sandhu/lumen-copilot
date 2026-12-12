"""Exercise the bounded load runner and its interruption cleanup."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def test_ingestion_cli_runs_without_deployment_settings(tmp_path: Path) -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if key in {"SYSTEMROOT", "PATH", "TEMP", "TMP", "LOCALAPPDATA"}
    }
    output = tmp_path / "trace.json"
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tests.eval.journey_ingestion",
            str(output),
            "--concurrency",
            "1",
            "--copies",
            "1",
        ],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    trace = json.loads(output.read_text(encoding="utf-8"))
    assert trace["cleanup_verified"] is True
    assert [item["status"] for item in trace["samples"]] == ["completed", "completed"]


async def test_ingestion_readback_is_searchable_and_permissioned(tmp_path: Path) -> None:
    from tests.eval.journey_ingestion import run_load
    from tests.eval.journey_metrics import summarize

    trace = await run_load(concurrency=1, copies=1, temporary_root=tmp_path)
    result = summarize(trace)
    assert trace.cleanup_verified is True
    assert result["attempted"] == 2
    assert result["successful"] == 2
    assert result["billed_usd_per_success"] is None
    assert all(item.checks == {"searchable": True, "permission": True} for item in trace.samples)
    assert all(item.phases_ms["application.ingest"] > 0 for item in trace.samples)
    assert result["peak_python_heap_bytes"] > 0
    assert not list(tmp_path.iterdir())


async def test_cancelled_ingestion_workspace_releases_its_own_resources(tmp_path: Path) -> None:
    from app.db import session
    from tests.eval.journey_ingestion import workspace

    entered = asyncio.Event()
    previous = session._sessionmaker

    async def runner() -> None:
        async with workspace(tmp_path) as database:
            assert database.is_file()
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(runner())
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert session._sessionmaker is previous
    assert not list(tmp_path.iterdir())
