"""Private framed sandbox transfer. The workload never sees this transport."""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Annotated, BinaryIO
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints

from lumen_sandbox_runner.models import ExecuteRequest

MEDIA_TYPE = "application/vnd.lumen.sandbox-v1"
CHUNK = 64 * 1024
MAX_HEADER = 1024 * 1024
MAX_INPUT = 32 * 1024 * 1024
MAX_FILES = 64
MAX_LEGACY_BYTES = 2 * 1024 * 1024


class InvalidTransfer(ValueError):
    """A malformed or unverified private transfer."""


def relative_input_path(raw: str) -> PurePosixPath:
    path = PurePosixPath(raw)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or path.as_posix() != raw
        or "\\" in raw
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)
    ):
        raise InvalidTransfer("invalid sandbox input destination")
    return path


class InputManifest(BaseModel):
    model_config = {"extra": "forbid"}

    ref_id: UUID
    revision_id: UUID | None = None
    dest_path: str = Field(min_length=1, max_length=1000)
    content_type: str = Field(default="application/octet-stream", min_length=1, max_length=120)
    size: int = Field(strict=True, ge=0, le=MAX_INPUT)
    sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class ExecuteManifest(BaseModel):
    model_config = {"extra": "forbid"}

    run: ExecuteRequest
    files: list[InputManifest] = Field(max_length=MAX_FILES)


@dataclass(slots=True)
class InputFile:
    manifest: InputManifest
    body: BinaryIO = field(repr=False)


@dataclass(slots=True)
class OutputFile:
    filename: str
    content_type: str
    size: int
    sha256: str
    body: BinaryIO = field(repr=False)

    def metadata(self) -> dict[str, object]:
        return {
            "filename": self.filename,
            "content_type": self.content_type,
            "size": self.size,
            "sha256": self.sha256,
        }


@dataclass(slots=True)
class Transfer:
    inputs: list[InputFile] = field(default_factory=list, repr=False)
    outputs: list[OutputFile] = field(default_factory=list, repr=False)

    def clear_outputs(self) -> None:
        for file in self.outputs:
            file.body.close()
        self.outputs.clear()

    def close(self) -> None:
        self.clear_outputs()
        for file in self.inputs:
            file.body.close()
        self.inputs.clear()


class _Reader:
    def __init__(self, source: AsyncIterator[bytes]) -> None:
        self.source = source
        self.remaining = memoryview(b"")

    async def take(self, budget: int) -> memoryview:
        while not self.remaining:
            try:
                self.remaining = memoryview(await anext(self.source))
            except StopAsyncIteration:
                return memoryview(b"")
        count = min(budget, len(self.remaining))
        chunk, self.remaining = self.remaining[:count], self.remaining[count:]
        return chunk

    async def exact(self, count: int) -> bytearray:
        data = bytearray()
        while len(data) < count:
            chunk = await self.take(count - len(data))
            if not chunk:
                raise InvalidTransfer("truncated sandbox transfer")
            data.extend(chunk)
        return data


async def receive(source: AsyncIterator[bytes], transfer: Transfer) -> ExecuteRequest:
    reader = _Reader(source)
    header_size = int.from_bytes(await reader.exact(4), "big")
    if not 0 < header_size <= MAX_HEADER:
        raise InvalidTransfer("invalid sandbox header length")
    envelope = ExecuteManifest.model_validate_json(await reader.exact(header_size))
    deadline = envelope.run.deadline_unix
    if envelope.run.inputs or sum(file.size for file in envelope.files) > MAX_INPUT:
        raise InvalidTransfer("sandbox input budget exceeded")
    if envelope.run.analytical and any(file.revision_id is None for file in envelope.files):
        raise InvalidTransfer("analytical input version is unavailable")
    paths = set()
    for file in envelope.files:
        path = relative_input_path(file.dest_path)
        if path in paths:
            raise InvalidTransfer("duplicate sandbox input destination")
        paths.add(path)
    if any(not paths.isdisjoint(path.parents) for path in paths):
        raise InvalidTransfer("conflicting sandbox input destinations")
    if deadline is None:
        deadline = time.time() + (envelope.run.wall_clock_seconds or 30)
        envelope.run.deadline_unix = deadline
    async with asyncio.timeout(max(0.0, deadline - time.time())):
        for manifest in envelope.files:
            body = tempfile.TemporaryFile()
            transfer.inputs.append(InputFile(manifest, body))
            remaining = manifest.size
            digest = hashlib.sha256()
            while remaining:
                part = await reader.take(min(CHUNK, remaining))
                if not part:
                    raise InvalidTransfer("truncated sandbox input")
                digest.update(part)
                body.write(part)
                remaining -= len(part)
            if digest.hexdigest() != manifest.sha256:
                raise InvalidTransfer("sandbox input checksum mismatch")
            body.seek(0)
        if await reader.take(1):
            raise InvalidTransfer("unexpected extra sandbox bytes")
    return envelope.run


def result_header(
    session_id: UUID, run: ExecuteRequest, result: object, transfer: Transfer
) -> bytes:
    data = json.dumps(
        {
            "session_id": str(session_id),
            "generation": run.generation,
            "execution_id": str(run.execution_id),
            "result": result,
            "files": [member.metadata() for member in transfer.outputs],
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    if not 0 < len(data) <= MAX_HEADER:
        raise InvalidTransfer("invalid sandbox result header")
    return len(data).to_bytes(4, "big") + data


async def read_legacy(source: AsyncIterator[bytes]) -> ExecuteRequest:
    data = bytearray()
    async for part in source:
        if len(data) + len(part) > MAX_HEADER + (MAX_LEGACY_BYTES * 4 // 3):
            raise InvalidTransfer("legacy sandbox request too large")
        data.extend(part)
    request = ExecuteRequest.model_validate_json(data)
    if sum(len(file.data_b64) for file in request.inputs) > MAX_LEGACY_BYTES * 4 // 3:
        raise InvalidTransfer("legacy sandbox inputs too large")
    return request
