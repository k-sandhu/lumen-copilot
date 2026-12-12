"""Gateway interface for an approved cross-encoder scorer."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol


class RankingGateway(Protocol):
    """Score a single batch of permission-checked query and passage pairs."""

    async def rerank(self, query: str, passages: tuple[str, ...]) -> Sequence[float]:
        """Return one relevance score per input passage, in input order."""
        ...
