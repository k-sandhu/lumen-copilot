"""Optional hosted WebSearchClient implementations (ADR-0032).

The caller owns tenant policy and authorization of the exact public query. There
is deliberately no environment lookup, automatic fallback or global client.
"""

from __future__ import annotations

import asyncio
import json
import math

import httpx

from app.domain.web_search import WebSearchResult
from app.search_web.client import (
    WebSearchRateLimited,
    WebSearchUnavailable,
    map_searxng_results,
)

_ENDPOINTS = {
    "brave": "https://api.search.brave.com/res/v1/web/search",
    "tavily": "https://api.tavily.com/search",
}
_MAX_BYTES = 1024 * 1024


def _parse_failure() -> WebSearchUnavailable:
    return WebSearchUnavailable("invalid search response", reason="parse_error")


async def _read(response: httpx.Response) -> object:
    if response.status_code == 429:
        raise WebSearchRateLimited("search provider rate limited")
    if response.status_code in (401, 403):
        raise WebSearchUnavailable("search provider denied request", reason="blocked")
    if response.status_code != 200:
        raise WebSearchUnavailable("search provider unavailable")
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise _parse_failure()
    data = bytearray()
    async for chunk in response.aiter_bytes():
        if len(data) + len(chunk) > _MAX_BYTES:
            raise _parse_failure()
        data.extend(chunk)
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise _parse_failure() from None


def _results(provider: str, payload: object, k: int) -> tuple[WebSearchResult, ...]:
    if not isinstance(payload, dict) or payload.get("error"):
        raise _parse_failure()
    group = payload.get("web") if provider == "brave" else payload
    if provider == "brave" and group is None and payload.get("type") == "search":
        return ()
    if not isinstance(group, dict) or not isinstance(group.get("results"), list):
        raise _parse_failure()
    # Both providers can report a modification date instead of publication.
    # Keep the strict publication field unknown. Reuse the same URL policy.
    # Never map the provider's synthesis or raw page text into fetched evidence.
    rows = [
        {
            "url": item.get("url"),
            "title": item.get("title"),
            "content": item.get("description" if provider == "brave" else "content"),
        }
        if isinstance(item, dict)
        else None
        for item in group["results"][:20]
    ]
    return map_searxng_results({"results": rows}, k=k)


class HostedWebSearchClient:
    """A fixed-origin search adapter bound to one provider and credential."""

    def __init__(
        self,
        provider: str,
        *,
        api_key: str,
        timeout_seconds: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if provider not in _ENDPOINTS:
            raise ValueError("invalid search provider")
        if not api_key or not all(33 <= ord(c) <= 126 for c in api_key):
            raise ValueError("invalid search credential")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("invalid search deadline")
        self._provider = provider
        self._key = api_key
        self._timeout = timeout_seconds
        self._transport = transport

    async def search(self, query: str, *, k: int) -> tuple[WebSearchResult, ...]:
        """Send only the authorized query and fixed provider options."""
        if not query.strip() or len(query) > 400 or type(k) is not int or not 1 <= k <= 20:
            raise ValueError("invalid hosted search request")
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        options: dict[str, object]
        if self._provider == "brave":
            if len(query.split()) > 75:
                raise ValueError("invalid hosted search request")
            headers["X-Subscription-Token"] = self._key
            options = {
                "q": query,
                "count": k,
                "text_decorations": False,
                "extra_snippets": False,
                "result_filter": ["web"],
            }
        else:
            headers["Authorization"] = f"Bearer {self._key}"
            options = {
                "query": query,
                "max_results": k,
                "search_depth": "basic",
                "include_answer": False,
                "include_raw_content": False,
            }
        try:
            async with (
                asyncio.timeout(self._timeout),
                httpx.AsyncClient(
                    trust_env=False,
                    follow_redirects=False,
                    timeout=self._timeout,
                    transport=self._transport,
                ) as client,
                client.stream(
                    "POST", _ENDPOINTS[self._provider], headers=headers, json=options
                ) as response,
            ):
                payload = await _read(response)
        except (TimeoutError, httpx.TimeoutException):
            raise WebSearchUnavailable("search provider timed out", reason="timeout") from None
        except httpx.HTTPError:
            raise WebSearchUnavailable("search provider unavailable") from None
        return _results(self._provider, payload, k)
