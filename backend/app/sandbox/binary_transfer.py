"""Metadata and bounded file streams for the token-gated runner seam."""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
from collections.abc import AsyncIterator
from pathlib import PurePosixPath
from typing import Any, BinaryIO, cast
from uuid import UUID

from app.sandbox.spec import OutputFile, StagedInput
from app.storage.file_data import FileData

MEDIA_TYPE = "application/vnd.lumen.sandbox-v1"
CHUNK = 64 * 1024
MAX_HEADER = 1024 * 1024
MAX_INPUT = 32 * 1024 * 1024
MAX_OUTPUT = 64 * 1024 * 1024
MAX_FILES = 64


class InvalidTransfer(ValueError):
    """A malformed or unverified private sandbox transfer."""


def _checksum(data: bytes | FileData) -> str:
    return hashlib.sha256(data).hexdigest() if isinstance(data, bytes) else data.sha256


def _destination(value: str) -> str:
    normalized = value.removeprefix("/workspace/inputs/").removeprefix("/inputs/")
    path = PurePosixPath(normalized)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or path.as_posix() != normalized
        or "\\" in normalized
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in normalized)
    ):
        raise InvalidTransfer("invalid sandbox input destination")
    return normalized


def request_header(run: dict[str, Any], inputs: tuple[StagedInput, ...]) -> bytes:
    if len(inputs) > MAX_FILES or sum(len(file.data) for file in inputs) > MAX_INPUT:
        raise InvalidTransfer("sandbox input budget exceeded")
    if any(
        not file.read_only or (run.get("analytical") and not file.revision_id) for file in inputs
    ):
        raise InvalidTransfer("sandbox input authority unavailable")
    files = [
        {
            "ref_id": str(file.ref_id),
            "revision_id": str(file.revision_id) if file.revision_id is not None else None,
            "dest_path": _destination(file.dest_path),
            "content_type": file.content_type,
            "size": len(file.data),
            "sha256": _checksum(file.data),
        }
        for file in inputs
    ]
    data = json.dumps(
        {"run": run, "files": files}, separators=(",", ":"), ensure_ascii=False
    ).encode()
    if not 0 < len(data) <= MAX_HEADER:
        raise InvalidTransfer("invalid sandbox header length")
    return len(data).to_bytes(4, "big") + data


async def request_bytes(header: bytes, inputs: tuple[StagedInput, ...]) -> AsyncIterator[bytes]:
    yield header
    for file in inputs:
        if isinstance(file.data, bytes):
            for start in range(0, len(file.data), CHUNK):
                yield file.data[start : start + CHUNK]
        else:
            body = file.data.body
            body.seek(0)
            while part := await asyncio.to_thread(body.read, CHUNK):
                yield part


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
        part, self.remaining = self.remaining[:count], self.remaining[count:]
        return part

    async def exact(self, count: int) -> bytearray:
        data = bytearray()
        while len(data) < count:
            part = await self.take(count - len(data))
            if not part:
                raise InvalidTransfer("truncated sandbox transfer")
            data.extend(part)
        return data


async def read_result(
    source: AsyncIterator[bytes],
    *,
    session_id: UUID,
    generation: int,
    execution_id: UUID,
    output_limit: int,
) -> tuple[dict[str, object], tuple[OutputFile, ...]]:
    reader = _Reader(source)
    header_size = int.from_bytes(await reader.exact(4), "big")
    if not 0 < header_size <= MAX_HEADER:
        raise InvalidTransfer("invalid sandbox header length")
    header = json.loads(await reader.exact(header_size))
    if (
        not isinstance(header, dict)
        or header.get("session_id") != str(session_id)
        or type(header.get("generation")) is not int
        or header.get("generation") != generation
        or header.get("execution_id") != str(execution_id)
    ):
        raise InvalidTransfer("sandbox result correlation mismatch")
    result, files = header.get("result"), header.get("files")
    if (
        not isinstance(result, dict)
        or result.get("output_files", []) != []
        or not isinstance(files, list)
        or len(files) > MAX_FILES
    ):
        raise InvalidTransfer("invalid sandbox result")
    outputs: list[OutputFile] = []
    budget = min(MAX_OUTPUT, output_limit)
    filenames: set[str] = set()
    try:
        for file in files:
            if not isinstance(file, dict):
                raise InvalidTransfer("invalid sandbox file description")
            size, filename = file.get("size"), file.get("filename")
            content_type, checksum = file.get("content_type"), file.get("sha256")
            if (
                type(size) is not int
                or not 0 <= size <= budget
                or not isinstance(filename, str)
                or _destination(filename) != filename
                or "/" in filename
                or len(filename.encode()) > 255
                or filename.casefold() in filenames
                or not isinstance(content_type, str)
                or not 0 < len(content_type) <= 120
                or not isinstance(checksum, str)
                or not len(checksum) == 64
            ):
                raise InvalidTransfer("invalid sandbox file description")
            filenames.add(filename.casefold())
            budget -= size
            body = cast(BinaryIO, tempfile.TemporaryFile())
            outputs.append(OutputFile(filename, content_type, FileData(size, checksum, body)))
            digest = hashlib.sha256()
            while size:
                part = await reader.take(min(size, CHUNK))
                if not part:
                    raise InvalidTransfer("truncated sandbox output")
                digest.update(part)
                body.write(part)
                size -= len(part)
            if digest.hexdigest() != checksum:
                raise InvalidTransfer("sandbox output checksum mismatch")
            body.seek(0)
        if await reader.take(1):
            raise InvalidTransfer("unexpected extra sandbox bytes")
        return result, tuple(outputs)
    except BaseException:
        for output in outputs:
            assert isinstance(output.data, FileData)
            output.data.body.close()
        raise
