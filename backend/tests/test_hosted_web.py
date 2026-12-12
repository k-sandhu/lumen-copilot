"""ADR-0032. Exercise both web-search providers through the production HTTP boundary."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator

import httpx
import pytest

from app.search_web.client import WebSearchRateLimited, WebSearchUnavailable
from app.search_web.hosted import HostedWebSearchClient

KEY = "test-secret-sentinel"
QUERY = "private-query-sentinel"
URL = "https://public.example/story"
DATE = "2025-11-01T08:00:00Z"


@pytest.mark.parametrize("provider", ["brave", "tavily"])
async def test_rank_and_provenance(provider: str, caplog: pytest.LogCaptureFixture) -> None:
    requests: list[httpx.Request] = []

    def handle(req: httpx.Request) -> httpx.Response:
        requests.append(req)
        rows = [
            {"url": "https://abc:pass@example.org/"},
            {"url": "http://127.0.0.1/admin"},
            {
                "url": URL,
                "title": " News ",
                "description": "B",
                "content": "T",
                "published_date": DATE,
                "page_age": DATE,
                "raw_content": "hidden",
            },
            {"url": URL + "/two", "published_date": "invalid", "age": "1 day ago"},
            {"url": URL + "/three"},
        ]
        data = {"results": rows, "answer": "unsupported"}
        return httpx.Response(200, json={"web": data} if provider == "brave" else data)

    caplog.set_level(logging.INFO)
    client = HostedWebSearchClient(
        provider, api_key=KEY, timeout_seconds=2, transport=httpx.MockTransport(handle)
    )
    first, second = await client.search(QUERY, k=2)
    assert first.url == URL and first.title == "News"
    assert first.snippet == ("B" if provider == "brave" else "T")
    assert first.fetched_passage is None
    assert second.url == URL + "/two" and second.published_at is None
    assert len(requests) == 1
    req = requests[0]
    assert req.method == "POST" and not req.url.query
    body = json.loads(req.content)
    if provider == "brave":
        assert str(req.url) == "https://api.search.brave.com/res/v1/web/search"
        assert req.headers["X-Subscription-Token"] == KEY
        assert body == {
            "q": QUERY,
            "count": 2,
            "text_decorations": False,
            "extra_snippets": False,
            "result_filter": ["web"],
        }
        assert first.published_at is None  # page age is not a verified publication date
    else:
        assert str(req.url) == "https://api.tavily.com/search"
        assert req.headers["Authorization"] == f"Bearer {KEY}"
        assert body == {
            "query": QUERY,
            "max_results": 2,
            "search_depth": "basic",
            "include_answer": False,
            "include_raw_content": False,
        }
        assert first.published_at is None  # May be a modification date.
    assert KEY not in req.content.decode()
    for token in (KEY, QUERY):
        assert token not in caplog.text and token not in repr(client)


@pytest.mark.parametrize(
    "status,reason",
    [
        (302, "unavailable"),
        (403, "blocked"),
        (429, "limited"),
        (503, "unavailable"),
        (200, "parse_error"),
    ],
)
async def test_fault_is_sanitized_without_redirect_or_retry(status: int, reason: str) -> None:
    seen = []

    def handle(req: httpx.Request) -> httpx.Response:
        seen.append(req.url)
        return httpx.Response(status, text=KEY + QUERY, headers={"location": URL})

    client = HostedWebSearchClient(
        "brave", api_key=KEY, timeout_seconds=2, transport=httpx.MockTransport(handle)
    )
    with pytest.raises((WebSearchRateLimited, WebSearchUnavailable)) as caught:
        await client.search(QUERY, k=5)
    assert len(seen) == 1
    exc = caught.value
    assert KEY not in str(exc) and QUERY not in str(exc)
    if reason == "limited":
        assert isinstance(exc, WebSearchRateLimited)
    else:
        assert isinstance(exc, WebSearchUnavailable) and exc.reason == reason


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "search", "web": None},
        {"type": "search", "web": {"results": []}},
        {"type": "search"},
    ],
)
async def test_empty_brave_envelope(payload: dict[str, object]) -> None:
    client = HostedWebSearchClient(
        "brave",
        api_key=KEY,
        timeout_seconds=2,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload)),
    )
    assert await client.search(QUERY, k=1) == ()


@pytest.mark.parametrize(
    "payload", [{}, {"web": None}, {"type": "search", "web": {}}, {"type": "other", "web": None}]
)
async def test_malformed_brave_envelope(payload: dict[str, object]) -> None:
    client = HostedWebSearchClient(
        "brave",
        api_key=KEY,
        timeout_seconds=2,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload)),
    )
    with pytest.raises(WebSearchUnavailable):
        await client.search(QUERY, k=1)


@pytest.mark.parametrize("failure", ["timeout", "cancel", "oversize", "compressed"])
async def test_stream_failure_closes_response(failure: str) -> None:
    class Stream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b" "
            if failure == "timeout":
                await asyncio.sleep(1)
            if failure == "cancel":
                raise asyncio.CancelledError
            if failure == "oversize":
                yield b" " * (1024 * 1024)
            pytest.fail("body must not be consumed further")

        async def aclose(self) -> None:
            self.closed = True

    stream = Stream()
    headers = {"Content-Encoding": "gzip"} if failure == "compressed" else {}
    client = HostedWebSearchClient(
        "brave",
        api_key=KEY,
        timeout_seconds=0.05,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, stream=stream, headers=headers)
        ),
    )
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else WebSearchUnavailable):
        await client.search(QUERY, k=1)
    assert stream.closed


async def test_no_dispatch_on_invalid_inputs() -> None:
    def never(_: httpx.Request) -> httpx.Response:
        pytest.fail("no outbound request allowed")

    brave = HostedWebSearchClient(
        "brave", api_key=KEY, timeout_seconds=1, transport=httpx.MockTransport(never)
    )
    with pytest.raises(ValueError):
        await brave.search("text " * 76, k=1)

    for provider, key, timeout in [
        ("other", KEY, 2),
        ("brave", " ", 2),
        ("tavily", "in\nvalid", 2),
        ("brave", KEY, 0),
    ]:
        with pytest.raises(ValueError):
            HostedWebSearchClient(provider, api_key=key, timeout_seconds=timeout)
    client = HostedWebSearchClient(
        "tavily", api_key=KEY, timeout_seconds=2, transport=httpx.MockTransport(never)
    )
    for query, k in [(" ", 1), (QUERY, 0), (QUERY, 21), (QUERY, True)]:
        with pytest.raises(ValueError):
            await client.search(query, k=k)


@pytest.mark.parametrize("kind", ["timeout", "cancel", "oversize", "broken", "blocked", "empty"])
async def test_bounded_failures_and_empty_success(kind: str) -> None:
    async def handle(req: httpx.Request) -> httpx.Response:
        if kind == "timeout":
            await asyncio.sleep(1)
        if kind == "cancel":
            raise asyncio.CancelledError
        if kind == "broken":
            raise httpx.ConnectError(KEY + QUERY)
        if kind == "oversize":
            return httpx.Response(200, content=b" " * 1_100_000 + b'{"results":[]}')
        return httpx.Response(
            200, json={"results": [{"url": "file:///x"}] if kind == "blocked" else []}
        )

    client = HostedWebSearchClient(
        "tavily", api_key=KEY, timeout_seconds=0.05, transport=httpx.MockTransport(handle)
    )
    if kind == "empty":
        assert await client.search(QUERY, k=1) == ()
    elif kind == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await client.search(QUERY, k=1)
    else:
        with pytest.raises(WebSearchUnavailable) as caught:
            await client.search(QUERY, k=1)
        assert (
            caught.value.reason
            == {
                "timeout": "timeout",
                "oversize": "parse_error",
                "broken": "unavailable",
                "blocked": "blocked",
            }[kind]
        )
        assert KEY not in str(caught.value)
