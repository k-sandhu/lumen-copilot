"""Pure ranking of passage objects that have already passed retrieval ACLs."""

from __future__ import annotations

from collections.abc import Sequence
from math import isfinite
from uuid import UUID

from app.domain.retrieval import RetrievedPassage

MAX_RERANK_CANDIDATES = 20
MAX_RERANK_QUERY_CHARS = 512
MAX_RERANK_PASSAGE_CHARS = 2000
MAX_RERANK_SECONDS = 1.0


class InvalidRankingScores(ValueError):
    """The scorer did not provide a complete finite result for the input batch."""


def unique_passages(passages: Sequence[RetrievedPassage]) -> list[RetrievedPassage]:
    """Preserve the earliest result for each chunk and exact source span."""
    chunk_ids: set[UUID] = set()
    spans: set[tuple[UUID, int, int]] = set()
    unique = []
    for passage in passages:
        span = (passage.document_id, passage.char_start, passage.char_end)
        if passage.chunk_id in chunk_ids or span in spans:
            continue
        chunk_ids.add(passage.chunk_id)
        spans.add(span)
        unique.append(passage)
    return unique


def order_by_relevance(
    passages: Sequence[RetrievedPassage], scores: Sequence[float]
) -> list[RetrievedPassage]:
    """Sort scored passages stably while retaining original passage metadata."""
    if not isinstance(scores, Sequence):
        raise InvalidRankingScores()
    count = len(passages)
    if len(scores) != count or not all(_is_score(score) for score in scores):
        raise InvalidRankingScores()
    ranked = sorted(range(count), key=scores.__getitem__, reverse=True)
    return [passages[index] for index in ranked]


def _is_score(score: object) -> bool:
    if isinstance(score, bool) or not isinstance(score, int | float):
        return False
    try:
        return isfinite(score)
    except OverflowError:
        return False
