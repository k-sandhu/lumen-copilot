"""Bounded, goal-directed & deterministic web crawler (spec 0054, #958).

Composes the pure domain policy (:mod:`app.domain.web_import`) with the
SSRF-hardened fetcher (:mod:`app.services.web_import.fetcher`):

* Validates every seed URL synchronously up front (SSRF-blocked seed -> 422);
* Enforces ``max_depth``, ``max_pages``, ``max_bytes_per_page``,
  ``max_total_bytes``, same-origin / explicit ``allowed_domains``,
  ``allowed_file_types``, and optional ``robots.txt`` checks (fetched through
  the same SSRF chokepoint);
* Eliminates duplicate links, redirect aliases, and cycles via URL and
  final-URL canonicalization;
* Supports goal-directed priority traversal (best-first over anchor/title/path
  relevance) as well as deterministic breadth-first traversal when no goal is
  supplied, plus cooperative cancellation via ``cancel_event``.
"""

from __future__ import annotations

import asyncio
import hashlib
import heapq
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx

from app.connectors.web.extract import parse_feed, parse_sitemap
from app.connectors.web.fetch import UrlBlockedError, validate_url_syntactic
from app.core.errors import ValidationError
from app.domain.web_import import (
    WEB_IMPORT_MAX_SKIPPED_REPORTED,
    DiscoveredWebItem,
    FailedWebUrl,
    GoalScorer,
    SkippedWebUrl,
    WebImportBounds,
    WebImportDiscoveryResult,
    WebImportStats,
    build_snippet,
    canonicalize_url,
    extract_html_document,
    is_url_in_scope,
    looks_like_disallowed_asset,
    url_origin,
)
from app.services.web_import.fetcher import (
    ContentTypeNotAllowedError,
    DomainBlockedError,
    FetchedResource,
    PageSizeExceededError,
    TotalBudgetExceededError,
    WebImportFetchError,
    fetch_bounded_resource,
)

# Conservative cap for a robots.txt file (RFC 9309 recommends <= 500 KiB; 64 KiB
# is plenty for standard policies without spending crawl byte budget).
_ROBOTS_MAX_BYTES = 64 * 1024


@dataclass(slots=True)
class _FrontierEntry:
    url: str
    canonical_url: str
    depth: int
    discovered_from: str | None
    is_seed: bool
    pre_score: float


class RobotsPolicyCache:
    """Per-crawl SSRF-guarded ``robots.txt`` cache keyed by ``(scheme, netloc)``."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        user_agent: str,
        timeout_seconds: float,
        max_redirects: int,
    ) -> None:
        self._client = client
        self._user_agent = user_agent
        self._timeout_seconds = timeout_seconds
        self._max_redirects = max_redirects
        # None = allow all (missing/unreachable robots.txt per RFC 9309).
        # "blocked" = robots.txt origin itself failed SSRF (fail closed).
        self._cache: dict[str, RobotFileParser | str | None] = {}

    async def is_allowed(self, url: str) -> tuple[bool, str]:
        """Return ``(allowed, reason_code)`` for ``url``.

        If fetching ``/robots.txt`` triggers an SSRF violation, fails closed
        with ``(False, "ssrf_blocked")``.
        """
        parts = urlsplit(url)
        origin_key = f"{parts.scheme.lower()}://{parts.netloc.lower()}"
        if origin_key not in self._cache:
            robots_url = urlunsplit((parts.scheme.lower(), parts.netloc, "/robots.txt", "", ""))
            origin_tuple = url_origin(robots_url)
            try:
                fetched = await fetch_bounded_resource(
                    robots_url,
                    client=self._client,
                    user_agent=self._user_agent,
                    timeout_seconds=min(self._timeout_seconds, 5.0),
                    max_bytes_per_page=_ROBOTS_MAX_BYTES,
                    remaining_total_bytes=_ROBOTS_MAX_BYTES,
                    max_redirects=min(self._max_redirects, 2),
                    allowed_file_types=frozenset({"txt"}),
                    domain_check=lambda candidate: url_origin(candidate) == origin_tuple,
                )
            except UrlBlockedError:
                self._cache[origin_key] = "blocked"
            except (
                DomainBlockedError,
                ContentTypeNotAllowedError,
                PageSizeExceededError,
                TotalBudgetExceededError,
                WebImportFetchError,
            ):
                # RFC 9309: unreachable / 404 / non-text robots.txt permits crawling.
                self._cache[origin_key] = None
            else:
                parser = RobotFileParser()
                parser.parse((fetched.text or "").splitlines())
                self._cache[origin_key] = parser

        cached = self._cache[origin_key]
        if cached == "blocked":
            return False, "ssrf_blocked"
        if cached is None or isinstance(cached, str):
            return True, ""
        if cached.can_fetch(self._user_agent, url) and cached.can_fetch("*", url):
            return True, ""
        return False, "robots_disallowed"


class BoundedWebCrawler:
    """Bounded, goal-directed & deterministic crawler with strict SSRF defense."""

    def __init__(
        self,
        *,
        user_agent: str,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._user_agent = user_agent
        self._http_client = http_client

    async def discover(
        self,
        *,
        seed_urls: Sequence[str],
        goal: str | None,
        bounds: WebImportBounds,
        cancel_event: asyncio.Event | None = None,
    ) -> WebImportDiscoveryResult:
        """Crawl from ``seed_urls`` within ``bounds`` and return a preview result.

        Raises:
            ValidationError: a seed URL fails syntactic or DNS/redirect SSRF
                validation (``code="url_blocked"`` -> 422).
        """
        # 1. Validate all seed URLs syntactically before any network I/O.
        validated_seeds: list[tuple[str, str]] = []
        seen_seed_canonical: set[str] = set()
        seed_origins_set: set[tuple[str, str, int]] = set()
        seed_hosts_set: set[str] = set()

        for raw_seed in seed_urls:
            stripped = raw_seed.strip()
            try:
                host = validate_url_syntactic(stripped)
            except UrlBlockedError as exc:
                raise ValidationError(exc.detail, code=exc.code) from exc
            canonical = canonicalize_url(stripped)
            seed_origins_set.add(url_origin(canonical))
            seed_hosts_set.add(host.lower())
            if canonical in seen_seed_canonical:
                continue
            seen_seed_canonical.add(canonical)
            validated_seeds.append((stripped, canonical))

        seed_origins = frozenset(seed_origins_set)
        seed_hosts = frozenset(seed_hosts_set)
        scorer = GoalScorer(goal)

        def _in_scope(candidate: str) -> bool:
            return is_url_in_scope(
                candidate,
                seed_origins=seed_origins,
                seed_hosts=seed_hosts,
                allowed_domains=bounds.allowed_domains,
                same_origin_only=bounds.same_origin_only,
            )

        # Priority queue entries: (priority_tuple, seq, _FrontierEntry)
        heap: list[tuple[tuple[int, float, int], int, _FrontierEntry]] = []
        seq = 0
        seen_urls: set[str] = set()
        seen_final_urls: set[str] = set()

        for raw_seed, canonical in validated_seeds:
            seen_urls.add(canonical)
            entry = _FrontierEntry(
                url=raw_seed,
                canonical_url=canonical,
                depth=0,
                discovered_from=None,
                is_seed=True,
                pre_score=1.0,
            )
            # Seeds always run first (tier 0).
            heapq.heappush(heap, ((0, -1.0, seq), seq, entry))
            seq += 1

        items: list[DiscoveredWebItem] = []
        skipped: list[SkippedWebUrl] = []
        skipped_count = 0
        failures: list[FailedWebUrl] = []
        fetched_pages = 0
        total_bytes_fetched = 0
        max_depth_reached = 0
        budget_exhausted = False
        budget_exhausted_reason: str | None = None
        cancelled = False

        def _record_skip(
            *, url: str, reason: str, detail: str, depth: int, discovered_from: str | None
        ) -> None:
            nonlocal skipped_count
            skipped_count += 1
            if len(skipped) < WEB_IMPORT_MAX_SKIPPED_REPORTED:
                skipped.append(
                    SkippedWebUrl(
                        url=url,
                        reason=reason,
                        detail=detail,
                        depth=depth,
                        discovered_from=discovered_from,
                    )
                )

        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(
            timeout=bounds.timeout_seconds,
            follow_redirects=False,
        )
        robots = (
            RobotsPolicyCache(
                client=client,
                user_agent=self._user_agent,
                timeout_seconds=bounds.timeout_seconds,
                max_redirects=bounds.max_redirects,
            )
            if bounds.respect_robots_txt
            else None
        )

        try:
            while heap:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break

                if fetched_pages >= bounds.max_pages:
                    budget_exhausted = True
                    budget_exhausted_reason = "max_pages"
                    while heap:
                        _, _, dropped = heapq.heappop(heap)
                        _record_skip(
                            url=dropped.url,
                            reason="page_budget_exceeded",
                            detail=f"max_pages budget ({bounds.max_pages}) exhausted",
                            depth=dropped.depth,
                            discovered_from=dropped.discovered_from,
                        )
                    break

                remaining_bytes = bounds.max_total_bytes - total_bytes_fetched
                if remaining_bytes <= 0:
                    budget_exhausted = True
                    budget_exhausted_reason = "max_total_bytes"
                    while heap:
                        _, _, dropped = heapq.heappop(heap)
                        _record_skip(
                            url=dropped.url,
                            reason="byte_budget_exceeded",
                            detail=f"max_total_bytes budget ({bounds.max_total_bytes}) exhausted",
                            depth=dropped.depth,
                            discovered_from=dropped.discovered_from,
                        )
                    break

                _, _, current = heapq.heappop(heap)

                # Check robots.txt before fetching (through the same SSRF guard).
                if robots is not None:
                    allowed, robots_reason = await robots.is_allowed(current.url)
                    if not allowed:
                        if current.is_seed and robots_reason == "ssrf_blocked":
                            raise ValidationError(
                                f"seed URL {current.url!r} failed SSRF guard",
                                code="url_blocked",
                            )
                        _record_skip(
                            url=current.url,
                            reason=robots_reason,
                            detail=(
                                "blocked by SSRF egress policy"
                                if robots_reason == "ssrf_blocked"
                                else "disallowed by robots.txt"
                            ),
                            depth=current.depth,
                            discovered_from=current.discovered_from,
                        )
                        continue

                try:
                    fetched = await fetch_bounded_resource(
                        current.url,
                        client=client,
                        user_agent=self._user_agent,
                        timeout_seconds=bounds.timeout_seconds,
                        max_bytes_per_page=bounds.max_bytes_per_page,
                        remaining_total_bytes=remaining_bytes,
                        max_redirects=bounds.max_redirects,
                        allowed_file_types=bounds.allowed_file_types,
                        domain_check=_in_scope,
                    )
                except UrlBlockedError as exc:
                    if current.is_seed:
                        raise ValidationError(exc.detail, code=exc.code) from exc
                    _record_skip(
                        url=current.url,
                        reason="ssrf_blocked",
                        detail=exc.detail,
                        depth=current.depth,
                        discovered_from=current.discovered_from,
                    )
                    continue
                except DomainBlockedError as exc:
                    if current.is_seed:
                        raise ValidationError(exc.detail, code=exc.code) from exc
                    _record_skip(
                        url=current.url,
                        reason="domain_not_allowed",
                        detail=exc.detail,
                        depth=current.depth,
                        discovered_from=current.discovered_from,
                    )
                    continue
                except ContentTypeNotAllowedError as exc:
                    _record_skip(
                        url=current.url,
                        reason="content_type_not_allowed",
                        detail=exc.detail,
                        depth=current.depth,
                        discovered_from=current.discovered_from,
                    )
                    continue
                except PageSizeExceededError as exc:
                    _record_skip(
                        url=current.url,
                        reason="page_size_exceeded",
                        detail=exc.detail,
                        depth=current.depth,
                        discovered_from=current.discovered_from,
                    )
                    continue
                except TotalBudgetExceededError as exc:
                    budget_exhausted = True
                    budget_exhausted_reason = "max_total_bytes"
                    _record_skip(
                        url=current.url,
                        reason="byte_budget_exceeded",
                        detail=exc.detail,
                        depth=current.depth,
                        discovered_from=current.discovered_from,
                    )
                    break
                except WebImportFetchError as exc:
                    failures.append(
                        FailedWebUrl(
                            url=current.url,
                            code=exc.code,
                            detail=exc.detail,
                            depth=current.depth,
                            discovered_from=current.discovered_from,
                        )
                    )
                    continue

                fetched_pages += 1
                total_bytes_fetched += len(fetched.body)
                max_depth_reached = max(max_depth_reached, current.depth)

                canonical_final = canonicalize_url(fetched.final_url)
                if canonical_final in seen_final_urls:
                    _record_skip(
                        url=current.url,
                        reason="duplicate",
                        detail=f"redirected to already-discovered URL {canonical_final}",
                        depth=current.depth,
                        discovered_from=current.discovered_from,
                    )
                    continue
                seen_final_urls.add(canonical_final)
                seen_urls.add(canonical_final)

                item, child_links = _process_fetched_resource(
                    fetched=fetched,
                    canonical_final=canonical_final,
                    depth=current.depth,
                    discovered_from=current.discovered_from,
                    scorer=scorer,
                )
                items.append(item)

                # Expand child links only while depth permits.
                next_depth = current.depth + 1
                for link_url, anchor_text, link_title in child_links:
                    if next_depth > bounds.max_depth:
                        _record_skip(
                            url=link_url,
                            reason="depth_exceeded",
                            detail=f"depth {next_depth} exceeds max_depth ({bounds.max_depth})",
                            depth=next_depth,
                            discovered_from=canonical_final,
                        )
                        continue

                    try:
                        validate_url_syntactic(link_url)
                    except UrlBlockedError as exc:
                        _record_skip(
                            url=link_url,
                            reason="ssrf_blocked",
                            detail=exc.detail,
                            depth=next_depth,
                            discovered_from=canonical_final,
                        )
                        continue

                    canonical_child = canonicalize_url(link_url)
                    if canonical_child in seen_urls or canonical_child in seen_final_urls:
                        _record_skip(
                            url=link_url,
                            reason="duplicate",
                            detail="URL already seen in this discovery run",
                            depth=next_depth,
                            discovered_from=canonical_final,
                        )
                        continue

                    if not _in_scope(canonical_child):
                        _record_skip(
                            url=link_url,
                            reason="domain_not_allowed",
                            detail="URL is outside allowed origin/domain scope",
                            depth=next_depth,
                            discovered_from=canonical_final,
                        )
                        continue

                    if looks_like_disallowed_asset(
                        canonical_child, allowed_file_types=bounds.allowed_file_types
                    ):
                        _record_skip(
                            url=link_url,
                            reason="content_type_not_allowed",
                            detail="URL extension is outside allowed file types",
                            depth=next_depth,
                            discovered_from=canonical_final,
                        )
                        continue

                    seen_urls.add(canonical_child)
                    pre_score, _ = scorer.score_link(
                        url=canonical_child,
                        anchor_text=anchor_text,
                        title=link_title,
                        depth=next_depth,
                    )
                    if scorer.is_goal_directed:
                        # Best-first by goal score, tie-broken by shallower depth then order.
                        priority = (1, -pre_score, next_depth)
                    else:
                        # Deterministic breadth-first traversal.
                        priority = (1, float(next_depth), seq)
                    heapq.heappush(
                        heap,
                        (
                            priority,
                            seq,
                            _FrontierEntry(
                                url=canonical_child,
                                canonical_url=canonical_child,
                                depth=next_depth,
                                discovered_from=canonical_final,
                                is_seed=False,
                                pre_score=pre_score,
                            ),
                        ),
                    )
                    seq += 1
        finally:
            if owns_client:
                await client.aclose()

        if scorer.is_goal_directed:
            items.sort(key=lambda it: (-it.relevance_score, it.depth, it.final_url))

        stats = WebImportStats(
            seed_count=len(validated_seeds),
            fetched_pages=fetched_pages,
            discovered_items=len(items),
            skipped_count=skipped_count,
            failed_count=len(failures),
            total_bytes_fetched=total_bytes_fetched,
            max_depth_reached=max_depth_reached,
            budget_exhausted=budget_exhausted,
            budget_exhausted_reason=budget_exhausted_reason,
            cancelled=cancelled,
            mode="goal_directed" if scorer.is_goal_directed else "deterministic",
        )
        return WebImportDiscoveryResult(
            items=tuple(items),
            skipped=tuple(skipped),
            failures=tuple(failures),
            stats=stats,
        )


def _process_fetched_resource(
    *,
    fetched: FetchedResource,
    canonical_final: str,
    depth: int,
    discovered_from: str | None,
    scorer: GoalScorer,
) -> tuple[DiscoveredWebItem, list[tuple[str, str, str]]]:
    """Extract title, snippet, text, relevance score, and child links from one fetch."""
    child_links: list[tuple[str, str, str]] = []
    title = ""
    description = ""
    extracted_text = ""

    if fetched.file_type == "html" and fetched.text is not None:
        parsed = extract_html_document(fetched.text, base_url=fetched.final_url)
        title = parsed.title
        description = parsed.description
        extracted_text = parsed.text
        child_links = [(link.url, link.anchor_text, link.title) for link in parsed.links]
    elif fetched.file_type == "xml" and fetched.text is not None:
        feed = parse_feed(fetched.text)
        if feed:
            title = f"Feed ({len(feed)} entries)"
            extracted_text = "\n".join(
                f"{entry.title}: {entry.summary}".strip(": ") for entry in feed
            )
            child_links = [(entry.url, entry.title, entry.summary) for entry in feed]
        else:
            sitemap = parse_sitemap(fetched.text)
            if sitemap:
                title = f"Sitemap ({len(sitemap)} URLs)"
                extracted_text = "\n".join(sitemap)
                child_links = [(loc, "", "") for loc in sitemap]
            else:
                extracted_text = fetched.text
                title = _title_from_url(canonical_final)
    elif fetched.text is not None:
        extracted_text = fetched.text.strip()
        first_line = next(
            (ln.strip().lstrip("# ").strip() for ln in extracted_text.splitlines() if ln.strip()),
            "",
        )
        title = first_line[:200] if first_line else _title_from_url(canonical_final)
    else:
        # Binary downloadable documents (PDF / DOCX): title from path; full text
        # extraction runs inside the quarantined ingestion pipeline on commit.
        title = _title_from_url(canonical_final)
        extracted_text = title

    if not title:
        title = _title_from_url(canonical_final)

    score, matched_terms = scorer.score_page(
        url=canonical_final,
        title=title,
        text=extracted_text,
        file_type=fetched.file_type,
        depth=depth,
    )
    snippet = build_snippet(extracted_text, description=description)
    content_sha256 = hashlib.sha256(fetched.body).hexdigest()

    item = DiscoveredWebItem(
        url=fetched.url,
        final_url=canonical_final,
        title=title[:512],
        content_type=fetched.content_type,
        file_type=fetched.file_type,
        size_bytes=len(fetched.body),
        depth=depth,
        discovered_from=discovered_from,
        redirect_chain=fetched.redirect_chain,
        relevance_score=score,
        matched_terms=matched_terms,
        snippet=snippet,
        content_sha256=content_sha256,
        link_count=len(child_links),
        render_mode="static",
    )
    return item, child_links


def _title_from_url(url: str) -> str:
    path = urlsplit(url).path.rstrip("/")
    if not path:
        return urlsplit(url).hostname or url
    segment = path.rsplit("/", 1)[-1]
    return segment or urlsplit(url).hostname or url


__all__ = ["BoundedWebCrawler", "RobotsPolicyCache"]
