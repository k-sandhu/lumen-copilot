"""Full-document summaries with explicit evidence coverage (#981, spec 0057).

A **bounded full-read mode**, distinct from ranked passage search: the model
reads the document's ordered chunks window by window (map), and one call
synthesises the cited notes into sections (reduce). The response states exactly
which chunks, pages/slides/sheets and revision were read, and which were not
and why. The pure policy (windowing, citation parsing, coverage) lives in
:mod:`app.domain.document_summary`; this service does the reads, the model
calls and the audit.

**Invariants (spec 0004):**

* INV-1/INV-2: the document is resolved through the retrieval permission
  chokepoint (:func:`get_permitted_document`). Missing, foreign-tenant and
  not-permitted ids all return ``None``, which is a 404 at the router. The
  ``audited_resource`` guard records a durable ``permission.denied``. The
  409/503 gates run only after visibility. Visibility is checked again after
  the model calls, so access lost mid-run also returns ``None`` and no summary.
  Only this document's own chunks are ever sent to the model.
* INV-3: every statement cites at least one chunk from a **covered** window of
  this document. Uncited lines are dropped (:func:`parse_cited_lines`).
* INV-6: every completed run emits ``document.summarized`` with coverage
  metadata and never any document or focus text.
* INV-8: not ready → 409 ``document_not_ready``; no extracted text → 409
  ``document_not_summarizable``; a budget above the deployment ceiling → 422.

Every model call goes through :class:`~app.llm.LLMGateway` (ADR-0004). Each is
output-capped, and all share one request deadline.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError, ConflictError, DependencyError, ValidationError
from app.core.logging import get_logger
from app.db.repositories import ChunkRepository, GroupRepository
from app.domain.audit import AuditAction, AuditActor
from app.domain.document_summary import (
    CitedLine,
    CoveredWindow,
    DocumentSummary,
    SummaryCitation,
    SummarySection,
    SummaryStatement,
    SummaryUsage,
    SummaryWindow,
    SynthesisStatus,
    UncoveredReason,
    WindowFailure,
    build_coverage,
    chunk_locations,
    parse_cited_lines,
    plan_windows,
)
from app.domain.entities import AuditOutcome, Chunk, Document, DocumentStatus
from app.domain.ingestion import ExtractionOutcome, SourceLocation
from app.domain.llm import ChatMessage, Completion, Role
from app.llm import LLMGateway
from app.retrieval.permissions import AllowSet
from app.retrieval.queries import get_permitted_document
from app.services.audit import AuditSink, PermissionDeniedContext, audited_resource
from app.services.prompts.document_summary import (
    DOCUMENT_SUMMARY_PROMPT_VERSION,
    MAP_SYSTEM_PROMPT,
    REDUCE_SYSTEM_PROMPT,
    render_map_request,
    render_reduce_request,
)

log = get_logger(__name__)

# Per-window and per-statement caps keep one verbose window from crowding out
# the rest of the document in the synthesis input.
_MAX_NOTES_PER_WINDOW = 20
_MAX_NOTE_CHARS = 600
_MAX_STATEMENT_CHARS = 1000
_SNIPPET_CHARS = 240
# The synthesis input is bounded at this many map windows' worth of notes. A
# larger note set falls back to per-window sections rather than reducing over
# a truncated (and therefore biased) subset.
_REDUCE_INPUT_WINDOWS = 4
_DEFAULT_HEADING = "Summary"
# Ingestion outcomes that mean there is no readable text at all.
_NO_TEXT_OUTCOMES = frozenset(
    {ExtractionOutcome.EMPTY, ExtractionOutcome.FAILED, ExtractionOutcome.UNSUPPORTED}
)


@dataclass(frozen=True, slots=True)
class DocumentSummaryLimits:
    """Deployment ceilings for one summary request (spec 0057 §5)."""

    max_chunks: int
    window_chars: int
    max_windows: int
    max_tokens: int
    timeout_seconds: float
    concurrency: int

    @classmethod
    def from_settings(cls, settings: Settings) -> DocumentSummaryLimits:
        return cls(
            max_chunks=settings.document_summary_max_chunks,
            window_chars=settings.document_summary_window_chars,
            max_windows=settings.document_summary_max_windows,
            max_tokens=settings.document_summary_max_tokens,
            timeout_seconds=settings.document_summary_timeout_seconds,
            concurrency=settings.document_summary_concurrency,
        )


@dataclass(frozen=True, slots=True)
class _Note:
    """A cited map-stage note and the window chunks it cites."""

    text: str
    chunks: tuple[Chunk, ...]
    window: int


@dataclass(frozen=True, slots=True)
class _WindowResult:
    window: SummaryWindow
    notes: tuple[_Note, ...] = ()
    failure: UncoveredReason | None = None


class _Spend:
    """Mutable per-request accounting of model calls (single event loop)."""

    def __init__(self) -> None:
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.model: str | None = None

    def record(self, completion: Completion) -> None:
        self.prompt_tokens += completion.usage.prompt_tokens
        self.completion_tokens += completion.usage.completion_tokens
        self.model = completion.model

    def usage(self) -> SummaryUsage:
        return SummaryUsage(
            model_calls=self.calls,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
        )


class DocumentSummaryService:
    """Summarize one permitted document with an explicit coverage record.

    Constructed per request from the token-bound tenant and user (never request
    input), the LLM gateway, the deployment limits, the audit sink and the
    mandatory denial context.
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        user_id: UUID,
        gateway: LLMGateway,
        limits: DocumentSummaryLimits,
        audit: AuditSink,
        denials: PermissionDeniedContext,
        request_id: str,
        source_ip: str,
    ) -> None:
        self._session = session
        self._tenant_id = tenant_id
        self._user_id = user_id
        self._gateway = gateway
        self._limits = limits
        self._audit = audit
        self._denials = denials
        self._denials.assert_user(tenant_id, user_id)
        self._request_id = request_id
        self._source_ip = source_ip
        self._chunks = ChunkRepository(session, tenant_id)
        self._groups = GroupRepository(session, tenant_id)

    # --- access -----------------------------------------------------------------

    async def _allow_set(self) -> AllowSet:
        """The requester's read allow-set, resolved fresh on every call.

        Not memoized: the post-run re-check must see a group removal that
        happened while the model was reading.
        """
        group_ids, external_group_ids = await self._groups.user_group_principals(self._user_id)
        return AllowSet.for_user(
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            group_ids=group_ids,
            external_group_ids=external_group_ids,
        )

    async def _visible(self, document_id: UUID) -> Document | None:
        return await get_permitted_document(
            self._session, allow_set=await self._allow_set(), document_id=document_id
        )

    # --- use case ---------------------------------------------------------------

    @audited_resource("document.summarize", "document", "document_id", missing_result=True)
    async def summarize(
        self,
        document_id: UUID,
        *,
        focus: str | None = None,
        max_chunks: int | None = None,
    ) -> DocumentSummary | None:
        """Read the whole document (within bounds) and return a cited summary.

        ``None`` means the document is not visible (404). See the module
        docstring for the 409/422/503 gates and the coverage rules.
        """
        started = time.monotonic()
        budget = self._limits.max_chunks if max_chunks is None else max_chunks
        if budget > self._limits.max_chunks:
            raise ValidationError(
                f"max_chunks may not exceed the deployment ceiling of {self._limits.max_chunks}.",
                code="summary_budget_exceeded",
            )
        document = await self._visible(document_id)
        if document is None:
            return None
        if document.status is not DocumentStatus.READY:
            raise ConflictError(
                "Document has not finished ingestion; it cannot be summarized yet.",
                code="document_not_ready",
            )
        chunks = await self._chunks.list_text_for_document(document.id)
        if not chunks or document.ingestion_outcome in _NO_TEXT_OUTCOMES:
            raise ConflictError(
                "Document has no extracted text to summarize.",
                code="document_not_summarizable",
            )
        if not self._gateway.enabled:
            raise DependencyError(
                "LLM provider is not configured (OPENROUTER_API_KEY is blank).",
                code="llm_unconfigured",
            )

        focus = (focus.strip() or None) if focus is not None else None
        plan = plan_windows(
            chunks,
            max_chunks=budget,
            window_chars=self._limits.window_chars,
            max_windows=self._limits.max_windows,
        )
        deadline = asyncio.get_running_loop().time() + self._limits.timeout_seconds
        spend = _Spend()
        results = await self._map(plan.windows, focus=focus, deadline=deadline, spend=spend)

        locations = document.source_locations
        coverage = build_coverage(
            chunks,
            covered=[
                CoveredWindow(index=r.window.index, chunks=r.window.chunks)
                for r in results
                if r.failure is None
            ],
            failed=[
                WindowFailure(chunks=r.window.chunks, reason=r.failure)
                for r in results
                if r.failure is not None
            ],
            unplanned=plan.unplanned,
            windows_planned=len(plan.windows),
            locations=locations,
            extraction_complete=document.ingestion_outcome in (None, ExtractionOutcome.INDEXED),
        )
        notes = [note for r in results for note in r.notes]
        sections: tuple[SummarySection, ...] = ()
        status: SynthesisStatus = "empty"
        if notes:
            reduced = await self._reduce(notes, focus=focus, deadline=deadline, spend=spend)
            if reduced is not None:
                sections, status = self._sections(reduced, notes, locations), "synthesized"
            else:
                sections, status = self._fallback_sections(results, locations), "fallback"

        # Access may have been lost while the model was reading. If so, return
        # nothing: the guard records the denial and the router answers 404.
        if await self._visible(document_id) is None:
            return None

        summary = DocumentSummary(
            document_id=document.id,
            filename=document.filename,
            revision_updated_at=document.updated_at,
            source_sha256=_source_sha256(document),
            prompt_version=DOCUMENT_SUMMARY_PROMPT_VERSION,
            model=spend.model,
            sections=sections,
            coverage=coverage,
            synthesis_status=status,
            usage=spend.usage(),
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
        await self._audit_summary(summary, focus_provided=focus is not None)
        log.info(
            "document_summary.completed",
            total_chunks=coverage.total_chunks,
            covered_chunks=coverage.covered_chunks,
            complete=coverage.complete,
            windows=coverage.windows_planned,
            synthesis=status,
        )
        return summary

    # --- map --------------------------------------------------------------------

    async def _map(
        self,
        windows: Sequence[SummaryWindow],
        *,
        focus: str | None,
        deadline: float,
        spend: _Spend,
    ) -> list[_WindowResult]:
        """Run one bounded map call per window, at most ``concurrency`` at once."""
        gate = asyncio.Semaphore(self._limits.concurrency)

        async def run(window: SummaryWindow) -> _WindowResult:
            async with gate:
                return await self._map_window(window, focus=focus, deadline=deadline, spend=spend)

        return list(await asyncio.gather(*(run(window) for window in windows)))

    async def _map_window(
        self,
        window: SummaryWindow,
        *,
        focus: str | None,
        deadline: float,
        spend: _Spend,
    ) -> _WindowResult:
        completion = await self._call(
            MAP_SYSTEM_PROMPT,
            render_map_request(focus, [chunk.text for chunk in window.chunks]),
            deadline=deadline,
            spend=spend,
        )
        if isinstance(completion, UncoveredReason):
            return _WindowResult(window=window, failure=completion)
        if completion.finish_reason == "length":
            # The notes stop mid-window: what the model skipped is unknown, so
            # none of this window is claimed and its partial notes are dropped.
            return _WindowResult(window=window, failure=UncoveredReason.OUTPUT_TRUNCATED)
        lines = parse_cited_lines(completion.content, source_count=len(window.chunks))
        notes = tuple(
            _Note(
                text=line.text[:_MAX_NOTE_CHARS],
                chunks=tuple(window.chunks[number - 1] for number in line.sources),
                window=window.index,
            )
            for line in lines[:_MAX_NOTES_PER_WINDOW]
        )
        return _WindowResult(window=window, notes=notes)

    # --- reduce -----------------------------------------------------------------

    async def _reduce(
        self,
        notes: Sequence[_Note],
        *,
        focus: str | None,
        deadline: float,
        spend: _Spend,
    ) -> list[CitedLine] | None:
        """Synthesise the notes into cited sections, or ``None`` to fall back."""
        if sum(len(note.text) for note in notes) > (
            self._limits.window_chars * _REDUCE_INPUT_WINDOWS
        ):
            return None
        completion = await self._call(
            REDUCE_SYSTEM_PROMPT,
            render_reduce_request(focus, [note.text for note in notes]),
            deadline=deadline,
            spend=spend,
        )
        if isinstance(completion, UncoveredReason) or completion.finish_reason == "length":
            return None
        lines = parse_cited_lines(completion.content, source_count=len(notes))
        return lines or None

    async def _call(
        self, system: str, user: str, *, deadline: float, spend: _Spend
    ) -> Completion | UncoveredReason:
        """One deadline-bounded gateway call; a failure becomes an uncovered reason."""
        if asyncio.get_running_loop().time() >= deadline:
            return UncoveredReason.DEADLINE_EXCEEDED
        spend.calls += 1
        try:
            async with asyncio.timeout_at(deadline):
                completion = await self._gateway.chat(
                    [
                        ChatMessage(role=Role.SYSTEM, content=system),
                        ChatMessage(role=Role.USER, content=user),
                    ],
                    max_tokens=self._limits.max_tokens,
                )
        except TimeoutError:
            return UncoveredReason.DEADLINE_EXCEEDED
        except AppError as exc:
            # Log the error type only, never prompt content.
            log.info("document_summary.call_failed", code=exc.code)
            return UncoveredReason.MODEL_ERROR
        spend.record(completion)
        return completion

    # --- shaping ----------------------------------------------------------------

    def _sections(
        self,
        lines: Sequence[CitedLine],
        notes: Sequence[_Note],
        locations: Sequence[SourceLocation],
    ) -> tuple[SummarySection, ...]:
        """Group reduce statements by heading, mapping note numbers to chunks."""
        groups: list[tuple[str, list[tuple[str, list[Chunk]]]]] = []
        for line in lines:
            heading = line.heading or _DEFAULT_HEADING
            if not groups or groups[-1][0] != heading:
                groups.append((heading, []))
            cited = _unique(chunk for number in line.sources for chunk in notes[number - 1].chunks)
            groups[-1][1].append((line.text[:_MAX_STATEMENT_CHARS], cited))
        return tuple(_section(heading, items, locations) for heading, items in groups)

    def _fallback_sections(
        self, results: Sequence[_WindowResult], locations: Sequence[SourceLocation]
    ) -> tuple[SummarySection, ...]:
        """One section per covered window, built straight from its cited notes."""
        return tuple(
            _section(
                f"Part {result.window.index + 1}",
                [(note.text, list(note.chunks)) for note in result.notes],
                locations,
            )
            for result in results
            if result.notes
        )

    # --- audit ------------------------------------------------------------------

    async def _audit_summary(self, summary: DocumentSummary, *, focus_provided: bool) -> None:
        """INV-6: one ``document.summarized`` event. Counts only, never text."""
        coverage = summary.coverage
        await self._audit.emit(
            action=AuditAction.DOCUMENT_SUMMARIZED,
            actor=AuditActor.user(self._user_id),
            resource_type="document",
            resource_id=str(summary.document_id),
            outcome=AuditOutcome.ALLOWED if coverage.covered_chunks else AuditOutcome.ERROR,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "form": "summary",
                "mode": "full_read",
                "prompt_version": summary.prompt_version,
                "model": summary.model,
                "source_sha256": summary.source_sha256,
                "complete": coverage.complete,
                "total_chunks": coverage.total_chunks,
                "covered_chunks": coverage.covered_chunks,
                "extraction_complete": coverage.extraction_complete,
                "windows_planned": coverage.windows_planned,
                "windows_completed": coverage.windows_completed,
                "uncovered_reasons": sorted({r.reason.value for r in coverage.uncovered_ranges}),
                "synthesis_status": summary.synthesis_status,
                "section_count": len(summary.sections),
                "citation_count": sum(len(s.citations) for s in summary.sections),
                "model_calls": summary.usage.model_calls,
                "prompt_tokens": summary.usage.prompt_tokens,
                "completion_tokens": summary.usage.completion_tokens,
                "elapsed_ms": summary.elapsed_ms,
                "focus_provided": focus_provided,
            },
        )


# --- helpers ------------------------------------------------------------------------


def _unique(chunks: Iterable[Chunk]) -> list[Chunk]:
    """``chunks`` without repeats, first occurrence first."""
    seen: set[UUID] = set()
    out: list[Chunk] = []
    for chunk in chunks:
        if chunk.id not in seen:
            seen.add(chunk.id)
            out.append(chunk)
    return out


def _section(
    heading: str,
    items: Sequence[tuple[str, list[Chunk]]],
    locations: Sequence[SourceLocation],
) -> SummarySection:
    cited = sorted(_unique(chunk for _, chunks in items for chunk in chunks), key=lambda c: c.ord)
    return SummarySection(
        heading=heading,
        statements=tuple(
            SummaryStatement(text=text, citation_chunk_ids=tuple(c.id for c in chunks))
            for text, chunks in items
        ),
        citations=tuple(
            SummaryCitation(
                chunk_id=chunk.id,
                ord=chunk.ord,
                char_start=chunk.char_start,
                char_end=chunk.char_end,
                snippet=chunk.text[:_SNIPPET_CHARS],
                locations=chunk_locations(chunk, locations),
            )
            for chunk in cited
        ),
    )


def _source_sha256(document: Document) -> str | None:
    value = (document.ingestion_fingerprint or {}).get("source_sha256")
    return value if isinstance(value, str) else None


__all__ = ["DocumentSummaryLimits", "DocumentSummaryService"]
