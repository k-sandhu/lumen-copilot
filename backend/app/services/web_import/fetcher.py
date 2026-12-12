"""SSRF-hardened, streaming-bounded HTTP resource fetcher for web imports.

Every outbound hop — seed URLs, discovered links, ``robots.txt`` probes, and
every ``3xx`` redirect target — passes through this single chokepoint:

1. Syntactic scheme/host/IP-literal guard (:func:`validate_url_syntactic`);
2. Optional domain-scope predicate (re-checked on every redirect hop so a
   public allowed page cannot 302-bounce onto an out-of-scope domain);
3. Resolve-all / reject-any DNS check (:func:`resolve_safe_ip_async`) blocking
   loopback, RFC-1918 private, link-local / cloud metadata ``169.254.169.254``,
   CGNAT ``100.64.0.0/10``, unspecified, reserved, multicast, and IPv4-mapped
   IPv6 addresses;
4. Socket IP pinning (:func:`pin_url_to_ip`) preserving ``Host`` + TLS SNI
   against DNS-rebind TOCTOU;
5. Manual redirect loop (``follow_redirects=False`` per request) capped at
   ``max_redirects``;
6. Streaming body read bounded by both per-page and remaining total byte caps
   after verifying ``2xx`` status and content-type allowlist.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from app.connectors.web.fetch import UrlBlockedError, validate_url_syntactic
from app.domain.web_import import infer_file_type
from app.net.egress import EgressBlockedError, pin_url_to_ip, resolve_safe_ip_async

_TEXT_FILE_TYPES = frozenset({"html", "txt", "md", "xml"})


class WebImportFetchError(Exception):
    """Typed non-SSRF fetch or policy failure for one candidate URL."""

    def __init__(self, detail: str, *, code: str) -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code


class DomainBlockedError(WebImportFetchError):
    """A URL or redirect target left the allowed origin / domain scope."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail, code="domain_not_allowed")


class ContentTypeNotAllowedError(WebImportFetchError):
    """A response declared a media type outside the import allowlist."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail, code="content_type_not_allowed")


class PageSizeExceededError(WebImportFetchError):
    """A single response exceeded ``max_bytes_per_page``."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail, code="page_size_exceeded")


class TotalBudgetExceededError(WebImportFetchError):
    """Reading the response would exceed the crawl's ``max_total_bytes`` budget."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail, code="byte_budget_exceeded")


@dataclass(frozen=True, slots=True)
class FetchedResource:
    """Validated bytes + metadata for one SSRF-checked HTTP fetch."""

    url: str
    final_url: str
    content_type: str
    file_type: str
    body: bytes
    text: str | None
    redirect_chain: tuple[str, ...]


async def fetch_bounded_resource(
    url: str,
    *,
    client: httpx.AsyncClient | None,
    user_agent: str,
    timeout_seconds: float,
    max_bytes_per_page: int,
    remaining_total_bytes: int,
    max_redirects: int,
    allowed_file_types: frozenset[str],
    domain_check: Callable[[str], bool] | None = None,
) -> FetchedResource:
    """Fetch one URL through full per-hop SSRF, domain, type, and byte bounds.

    Raises:
        UrlBlockedError: scheme, IP literal, DNS resolution, or redirect hop
            violated the SSRF egress guard (or redirect cap exceeded).
        DomainBlockedError: URL or redirect hop left the allowed domain scope.
        ContentTypeNotAllowedError: response content type is not allowlisted.
        PageSizeExceededError: response exceeded ``max_bytes_per_page``.
        TotalBudgetExceededError: response exceeded ``remaining_total_bytes``.
        WebImportFetchError: transport error or non-2xx HTTP status.
    """
    if remaining_total_bytes <= 0:
        raise TotalBudgetExceededError("total byte budget exhausted before fetch")

    owns_client = client is None
    active = client or httpx.AsyncClient(
        timeout=timeout_seconds,
        follow_redirects=False,
    )
    current = url
    redirect_chain: list[str] = []

    try:
        for _hop in range(max_redirects + 1):
            # 1. Syntactic SSRF check (scheme + IP literal)
            host = validate_url_syntactic(current)

            # 2. Domain / origin scope check (before DNS / socket)
            if domain_check is not None and not domain_check(current):
                raise DomainBlockedError(f"host {host!r} is outside allowed domain scope")

            # 3. Full resolve-all / reject-any DNS SSRF guard off the event loop
            try:
                safe_ip = await resolve_safe_ip_async(host)
            except EgressBlockedError as exc:
                raise UrlBlockedError(str(exc)) from exc

            # 4. Pin TCP target to the validated IP, preserving Host + TLS SNI
            pinned = pin_url_to_ip(current, safe_ip)
            parts = urlsplit(current)
            host_header = parts.netloc

            try:
                async with active.stream(
                    "GET",
                    pinned,
                    headers={"Host": host_header, "User-Agent": user_agent},
                    extensions={"sni_hostname": host},
                    follow_redirects=False,
                    timeout=timeout_seconds,
                ) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise UrlBlockedError(f"redirect from {current!r} had no Location")
                        redirect_chain.append(current)
                        current = str(httpx.URL(current).join(location))
                        continue

                    if not response.is_success:
                        raise WebImportFetchError(
                            f"fetch of {current!r} returned HTTP {response.status_code}",
                            code="fetch_failed",
                        )

                    raw_ct = response.headers.get("content-type", "")
                    bare_ct = raw_ct.split(";", 1)[0].strip().lower()
                    file_type = infer_file_type(bare_ct, current)
                    if file_type is None or file_type not in allowed_file_types:
                        raise ContentTypeNotAllowedError(
                            f"content-type {bare_ct or '(missing)'!r} is not allowed"
                        )

                    # Fast-reject on honest Content-Length before streaming chunks.
                    cl_header = response.headers.get("content-length")
                    if cl_header is not None:
                        try:
                            declared_len = int(cl_header.strip())
                        except ValueError:
                            declared_len = -1
                        if declared_len > max_bytes_per_page:
                            raise PageSizeExceededError(
                                f"response declares {declared_len} bytes; "
                                f"limit is {max_bytes_per_page} bytes"
                            )
                        if declared_len > remaining_total_bytes:
                            raise TotalBudgetExceededError(
                                f"response declares {declared_len} bytes; "
                                f"remaining budget is {remaining_total_bytes} bytes"
                            )

                    # Stream body enforcing both per-page and total byte caps.
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > max_bytes_per_page:
                            raise PageSizeExceededError(
                                f"response exceeded per-page limit of {max_bytes_per_page} bytes"
                            )
                        if total > remaining_total_bytes:
                            raise TotalBudgetExceededError(
                                f"response exceeded remaining total budget of "
                                f"{remaining_total_bytes} bytes"
                            )
                        chunks.append(chunk)

                    body = b"".join(chunks)
                    text: str | None = None
                    if file_type in _TEXT_FILE_TYPES:
                        text = body.decode(response.encoding or "utf-8", errors="replace")

                    effective_ct = bare_ct or _default_mime_for_file_type(file_type)
                    return FetchedResource(
                        url=url,
                        final_url=current,
                        content_type=effective_ct,
                        file_type=file_type,
                        body=body,
                        text=text,
                        redirect_chain=tuple(redirect_chain),
                    )
            except (
                UrlBlockedError,
                DomainBlockedError,
                ContentTypeNotAllowedError,
                PageSizeExceededError,
                TotalBudgetExceededError,
                WebImportFetchError,
            ):
                raise
            except httpx.HTTPError as exc:
                raise WebImportFetchError(
                    f"could not fetch {current!r}: {type(exc).__name__}",
                    code="fetch_failed",
                ) from exc

        raise UrlBlockedError(f"too many redirects (> {max_redirects}) starting from {url!r}")
    finally:
        if owns_client:
            await active.aclose()


def _default_mime_for_file_type(file_type: str) -> str:
    return {
        "html": "text/html",
        "txt": "text/plain",
        "md": "text/markdown",
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "xml": "application/xml",
    }.get(file_type, "application/octet-stream")


__all__ = [
    "ContentTypeNotAllowedError",
    "DomainBlockedError",
    "FetchedResource",
    "PageSizeExceededError",
    "TotalBudgetExceededError",
    "WebImportFetchError",
    "fetch_bounded_resource",
]
