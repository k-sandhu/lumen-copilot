"""Content-free, current-generation ingestion metrics (spec 0024)."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from heapq import heappush, heappushpop
from uuid import UUID

# Never use arbitrary worker codes, error messages or metadata keys as labels.
_FAILURES = {
    "ingestion_storage_error": ("fetch", "storage"),
    "document_parse_error": ("extract", "parse"),
    "document_empty": ("extract", "empty"),
    "ingestion_embedding_error": ("embed", "embedding"),
    "embedding_dimension_mismatch": ("embed", "embedding"),
    "embedding_count_mismatch": ("embed", "embedding"),
    "legacy_chunk_shape_mismatch": ("persist", "database"),
    "ingestion_database_error": ("persist", "database"),
    "ingestion_index_error": ("index", "indexing"),
    "embedding_space_mismatch": ("index", "embedding"),
    "media_ingestion_failed": ("media", "media"),
    "ingestion_internal_error": ("unknown", "internal"),
    "ingestion_retries_exhausted": ("unknown", "retries"),
}
_STAGES = ("fetch", "extract", "chunk", "embed", "persist", "index", "media")


@dataclass(frozen=True)
class IngestionSample:
    document_id: UUID
    filename: str
    mime_type: str
    status: str
    attempts: int
    created_at: datetime
    updated_at: datetime
    failure_code: str | None
    timing: object


@dataclass(frozen=True)
class IngestionFile:
    document_id: UUID
    filename: str
    mime_type: str
    status: str
    generation: int | None
    latency_ms: float | None
    stage_ms: dict[str, float]
    failure_stage: str | None
    failure_category: str | None


@dataclass(frozen=True)
class IngestionLatency:
    samples: int
    p50_ms: float | None
    p95_ms: float | None
    max_ms: float | None


@dataclass(frozen=True)
class IngestionFailureGroup:
    stage: str
    category: str
    count: int


@dataclass(frozen=True)
class IngestionDiagnostics:
    collection_id: UUID
    waiting: int
    processed: int
    failed: int
    cancelled: int
    retries: int
    latency: IngestionLatency
    stages: dict[str, IngestionLatency]
    failures: list[IngestionFailureGroup]
    slow_files: list[IngestionFile]
    failed_files: list[IngestionFile]


def _latency(values: list[float]) -> IngestionLatency:
    """Nearest rank, using integer arithmetic for ceil(p*n/100) - 1."""
    n = len(values)
    if not n:
        return IngestionLatency(0, None, None, None)
    values.sort()
    return IngestionLatency(n, values[(50 * n - 1) // 100], values[(95 * n - 1) // 100], values[-1])


def _duration(value: object) -> float | None:
    # A finite millisecond value within the span of Python's datetime range.
    if isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value < 3.16e14:
        return float(value)
    return None


def _measurements(row: IngestionSample) -> tuple[float | None, dict[str, float]]:
    if row.timing is None:
        delta = (row.updated_at - row.created_at).total_seconds() * 1000
        return (delta if delta > 0 else None), {}
    if not isinstance(row.timing, dict) or row.timing.get("generation") != row.attempts:
        return None, {}
    stages = row.timing.get("stage_ms")
    measured = {
        key: ms
        for key in _STAGES
        if isinstance(stages, dict) and (ms := _duration(stages.get(key))) is not None
    }
    return _duration(row.timing.get("latency_ms")), measured


_Ranking = list[tuple[float, int, IngestionFile]]


class IngestionSummary:
    """Keep only exact numeric samples and two bounded heaps of file details."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.counts: Counter[str] = Counter()
        self.retries = 0
        self.failures: Counter[tuple[str, str]] = Counter()
        self.latencies: list[float] = []
        self.stages: dict[str, list[float]] = defaultdict(list)
        self.slow: _Ranking = []
        self.failed: _Ranking = []

    def _rank(self, ranking: _Ranking, file: IngestionFile) -> None:
        ms = file.latency_ms
        item = (ms if ms is not None else -1.0, -file.document_id.int, file)
        if len(ranking) < self.limit:
            heappush(ranking, item)
        else:
            heappushpop(ranking, item)

    def add(self, row: IngestionSample) -> None:
        self.counts[row.status] += 1
        self.retries += max(row.attempts - 1, 0)
        if row.status not in {"ready", "failed"}:
            return
        latency, stages = _measurements(row)
        for key, ms in stages.items():
            self.stages[key].append(ms)
        stage = category = None
        if row.status == "failed":
            stage, category = _FAILURES.get(row.failure_code or "", ("unknown", "unknown"))
            self.failures[stage, category] += 1
        file = IngestionFile(
            row.document_id,
            row.filename,
            row.mime_type,
            row.status,
            row.attempts if row.attempts > 0 else None,
            latency,
            stages,
            stage,
            category,
        )
        if latency is not None:
            self.latencies.append(latency)
            self._rank(self.slow, file)
        if row.status == "failed":
            self._rank(self.failed, file)

    def result(self, collection_id: UUID) -> IngestionDiagnostics:
        return IngestionDiagnostics(
            collection_id=collection_id,
            waiting=self.counts["pending"] + self.counts["processing"],
            processed=self.counts["ready"],
            failed=self.counts["failed"],
            cancelled=self.counts["cancelled"],
            retries=self.retries,
            latency=_latency(self.latencies),
            stages={key: _latency(values) for key, values in sorted(self.stages.items())},
            failures=[
                IngestionFailureGroup(*pair, count) for pair, count in sorted(self.failures.items())
            ],
            slow_files=[file for _, _, file in sorted(self.slow, reverse=True)],
            failed_files=[file for _, _, file in sorted(self.failed, reverse=True)],
        )
