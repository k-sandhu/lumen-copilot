"""Full-document summary policy: windowing, citation parsing, coverage (#981).

Pure domain (no I/O, no framework imports). ``services.document_summary_service``
does the reads and model calls; this module decides:

* how a document's ordered chunks are packed into bounded model windows, and
  which chunks fall outside the budget (:func:`plan_windows`);
* which model output lines are citable. A line must cite at least one in-range
  numbered source, or it is dropped (INV-3, :func:`parse_cited_lines`);
* what was actually read (:func:`build_coverage`). ``complete`` is true only when
  every chunk was covered **and** extraction itself was complete, so budget
  exhaustion, deadlines, provider errors, truncated outputs and extraction gaps
  can never claim complete coverage (spec 0057 §4).
"""

from __future__ import annotations

import enum
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from app.domain.entities import Chunk
from app.domain.ingestion import SourceLocation


class UncoveredReason(str, enum.Enum):
    """Why a chunk was not read by the model (``uncovered_ranges[].reason``)."""

    BUDGET_EXHAUSTED = "budget_exhausted"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    MODEL_ERROR = "model_error"
    OUTPUT_TRUNCATED = "output_truncated"


SectionStatus = Literal["covered", "partial", "uncovered", "no_text"]


@dataclass(frozen=True, slots=True)
class SummaryWindow:
    """One bounded model call's worth of consecutive chunks."""

    index: int
    chunks: tuple[Chunk, ...]


@dataclass(frozen=True, slots=True)
class WindowPlan:
    """The planned windows plus every chunk the budget could not reach."""

    windows: tuple[SummaryWindow, ...]
    unplanned: tuple[Chunk, ...]


@dataclass(frozen=True, slots=True)
class CoveredWindow:
    """A window whose map call returned in time with a complete output."""

    index: int
    chunks: tuple[Chunk, ...]


@dataclass(frozen=True, slots=True)
class WindowFailure:
    """Chunks a planned window failed to cover, and why."""

    chunks: tuple[Chunk, ...]
    reason: UncoveredReason


@dataclass(frozen=True, slots=True)
class CitedLine:
    """One model output line that cites at least one valid numbered source."""

    text: str
    sources: tuple[int, ...]
    heading: str | None = None


@dataclass(frozen=True, slots=True)
class UncoveredRange:
    """A maximal run of consecutive chunks left unread for the same reason."""

    start_ord: int
    end_ord: int
    chunk_count: int
    char_start: int
    char_end: int
    reason: UncoveredReason
    locations: tuple[SourceLocation, ...]


@dataclass(frozen=True, slots=True)
class SectionCoverage:
    """How much of one page/slide/sheet the model read."""

    location: SourceLocation
    status: SectionStatus


@dataclass(frozen=True, slots=True)
class Coverage:
    """The explicit evidence-coverage record returned with every summary."""

    complete: bool
    total_chunks: int
    covered_chunks: int
    coverage_ratio: float
    extraction_complete: bool
    windows_planned: int
    windows_completed: int
    uncovered_ranges: tuple[UncoveredRange, ...]
    sections: tuple[SectionCoverage, ...]


# --- Planning -------------------------------------------------------------------


def plan_windows(
    chunks: Sequence[Chunk], *, max_chunks: int, window_chars: int, max_windows: int
) -> WindowPlan:
    """Pack ``chunks`` (already in ``ord`` order) into bounded windows.

    A window holds consecutive chunks whose texts total at most ``window_chars``.
    A single chunk longer than that still gets its own window: it is never
    truncated or silently skipped. Packing stops at ``max_chunks`` chunks or
    ``max_windows`` windows. Everything after that is returned as ``unplanned``
    so the caller reports it as ``budget_exhausted``.
    """
    windows: list[SummaryWindow] = []
    current: list[Chunk] = []
    size = 0
    planned = 0
    for chunk in chunks:
        if planned >= max_chunks:
            break
        if current and size + len(chunk.text) > window_chars:
            windows.append(SummaryWindow(index=len(windows), chunks=tuple(current)))
            current, size = [], 0
            if len(windows) >= max_windows:
                break
        current.append(chunk)
        size += len(chunk.text)
        planned += 1
    if current and len(windows) < max_windows:
        windows.append(SummaryWindow(index=len(windows), chunks=tuple(current)))
    placed = sum(len(w.chunks) for w in windows)
    return WindowPlan(windows=tuple(windows), unplanned=tuple(chunks[placed:]))


# --- Citation parsing (INV-3) -----------------------------------------------------

_MARKER = re.compile(r"\s*\[(\d+(?:\s*,\s*\d+)*)\]")
_BULLET = re.compile(r"^\s*(?:[-*•]|\d{1,3}[.)])\s+")
_HEADING = re.compile(r"^\s*#{1,6}\s*(.+?)\s*#*\s*$")


def parse_cited_lines(text: str, *, source_count: int) -> list[CitedLine]:
    """Return the lines of ``text`` that cite at least one source in ``1..source_count``.

    Markers are ``[n]``, ``[n][m]`` or ``[n, m]``. They are removed from the
    returned text, and out-of-range numbers are discarded. A line left with no
    valid source is **dropped**: an uncited claim never reaches the reader
    (INV-3). Markdown headings (``## Title``) are not claims. They label the
    lines that follow them.
    """
    heading: str | None = None
    out: list[CitedLine] = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        heading_match = _HEADING.match(raw)
        if heading_match:
            heading = _MARKER.sub("", heading_match.group(1)).strip() or None
            continue
        sources: list[int] = []
        for group in _MARKER.findall(raw):
            for token in group.split(","):
                number = int(token)
                if 1 <= number <= source_count and number not in sources:
                    sources.append(number)
        statement = _BULLET.sub("", _MARKER.sub("", raw)).strip()
        if sources and statement:
            out.append(CitedLine(text=statement, sources=tuple(sources), heading=heading))
    return out


# --- Coverage ----------------------------------------------------------------------


def _overlaps(start: int, end: int, location: SourceLocation) -> bool:
    return start < location.char_end and end > location.char_start


def locations_for_span(
    start: int, end: int, locations: Iterable[SourceLocation]
) -> tuple[SourceLocation, ...]:
    """The pages/slides/sheets a half-open character span touches."""
    return tuple(location for location in locations if _overlaps(start, end, location))


def chunk_locations(
    chunk: Chunk, document_locations: Sequence[SourceLocation]
) -> tuple[SourceLocation, ...]:
    """The source parts a chunk cites: the document map, else the chunk's own tags."""
    if document_locations:
        return locations_for_span(chunk.char_start, chunk.char_end, document_locations)
    return chunk.source_locations


def build_coverage(
    chunks: Sequence[Chunk],
    *,
    covered: Sequence[CoveredWindow],
    failed: Sequence[WindowFailure],
    unplanned: Sequence[Chunk],
    windows_planned: int,
    locations: Sequence[SourceLocation],
    extraction_complete: bool,
) -> Coverage:
    """Derive the coverage record from what each chunk's window achieved.

    A chunk is covered only if it sat in a :class:`CoveredWindow`. Failed and
    unplanned chunks are grouped into maximal same-reason runs by ``ord``. Each
    source location is scored by the chunks whose spans overlap it. A location
    no chunk overlaps (a blank or image-only page) is ``no_text`` and blocks
    ``complete``.
    """
    covered_ords = {chunk.ord for window in covered for chunk in window.chunks}
    reasons: dict[int, UncoveredReason] = {}
    for failure in failed:
        for chunk in failure.chunks:
            reasons[chunk.ord] = failure.reason
    for chunk in unplanned:
        reasons[chunk.ord] = UncoveredReason.BUDGET_EXHAUSTED

    ranges: list[UncoveredRange] = []
    run: list[Chunk] = []
    run_reason: UncoveredReason | None = None

    def close_run() -> None:
        if run and run_reason is not None:
            start, end = run[0].char_start, max(c.char_end for c in run)
            ranges.append(
                UncoveredRange(
                    start_ord=run[0].ord,
                    end_ord=run[-1].ord,
                    chunk_count=len(run),
                    char_start=start,
                    char_end=end,
                    reason=run_reason,
                    locations=locations_for_span(start, end, locations),
                )
            )

    for chunk in chunks:
        if chunk.ord in covered_ords:
            close_run()
            run, run_reason = [], None
            continue
        # A chunk that was never planned nor failed cannot be claimed as read.
        reason = reasons.get(chunk.ord, UncoveredReason.BUDGET_EXHAUSTED)
        if run and (reason is not run_reason or chunk.ord != run[-1].ord + 1):
            close_run()
            run = []
        run.append(chunk)
        run_reason = reason
    close_run()

    sections: list[SectionCoverage] = []
    for location in locations:
        overlapping = [c for c in chunks if _overlaps(c.char_start, c.char_end, location)]
        status: SectionStatus
        if not overlapping:
            status = "no_text"
        elif all(c.ord in covered_ords for c in overlapping):
            status = "covered"
        elif any(c.ord in covered_ords for c in overlapping):
            status = "partial"
        else:
            status = "uncovered"
        sections.append(SectionCoverage(location=location, status=status))

    total = len(chunks)
    covered_count = sum(1 for c in chunks if c.ord in covered_ords)
    complete = (
        total > 0
        and covered_count == total
        and extraction_complete
        and all(s.status != "no_text" for s in sections)
    )
    return Coverage(
        complete=complete,
        total_chunks=total,
        covered_chunks=covered_count,
        coverage_ratio=(covered_count / total) if total else 0.0,
        extraction_complete=extraction_complete,
        windows_planned=windows_planned,
        windows_completed=len(covered),
        uncovered_ranges=tuple(ranges),
        sections=tuple(sections),
    )


# --- Result value objects ------------------------------------------------------------


SynthesisStatus = Literal["synthesized", "fallback", "empty"]


@dataclass(frozen=True, slots=True)
class SummaryCitation:
    """A supporting span: one real chunk of the summarized document (INV-3)."""

    chunk_id: UUID
    ord: int
    char_start: int
    char_end: int
    snippet: str
    locations: tuple[SourceLocation, ...]


@dataclass(frozen=True, slots=True)
class SummaryStatement:
    """One summary claim and the chunks that support it (never empty)."""

    text: str
    citation_chunk_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class SummarySection:
    """A headed group of statements plus the union of their citations."""

    heading: str
    statements: tuple[SummaryStatement, ...]
    citations: tuple[SummaryCitation, ...]


@dataclass(frozen=True, slots=True)
class SummaryUsage:
    """Model spend for one summary: attempted calls and reported tokens."""

    model_calls: int
    prompt_tokens: int
    completion_tokens: int


@dataclass(frozen=True, slots=True)
class DocumentSummary:
    """A full-read summary of one document revision with its coverage record."""

    document_id: UUID
    filename: str
    revision_updated_at: datetime
    source_sha256: str | None
    prompt_version: str
    model: str | None
    sections: tuple[SummarySection, ...]
    coverage: Coverage
    synthesis_status: SynthesisStatus
    usage: SummaryUsage
    elapsed_ms: int
