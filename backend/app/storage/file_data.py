"""Seekable content verified by a trusted streaming receiver."""

from dataclasses import dataclass, field
from typing import BinaryIO


@dataclass(frozen=True, slots=True)
class FileData:
    size_bytes: int
    sha256: str
    body: BinaryIO = field(repr=False)

    def __len__(self) -> int:
        return self.size_bytes
