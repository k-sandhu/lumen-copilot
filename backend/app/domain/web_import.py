"""Pure domain policy, URL canonicalization, HTML link extraction, and goal scoring.

Zero I/O and zero framework imports (backend/AGENTS.md: ``domain/`` is pure).
All bounded web-import invariants that can be proven without network or database
state live here:

* URL canonicalization (tracking-parameter removal, fragment stripping, dot-segment
  normalization) for cycle prevention and duplicate elimination;
* domain / origin allowlist evaluation (same-origin default + explicit allowlist);
* file-type / MIME allowlist resolution;
* HTML text + link extraction stripping scripts, styles, SVGs, iframes, and
  tracking boilerplate;
* deterministic and goal-directed link/document relevance scoring.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from uuid import UUID

# --- Hard protocol ceilings (INV-8) -----------------------------------------

WEB_IMPORT_MAX_SEEDS = 10
WEB_IMPORT_DEFAULT_MAX_DEPTH = 1
WEB_IMPORT_DEFAULT_MAX_PAGES = 15
WEB_IMPORT_DEFAULT_MAX_BYTES_PER_PAGE = 2 * 1024 * 1024  # 2 MiB
WEB_IMPORT_DEFAULT_MAX_TOTAL_BYTES = 10 * 1024 * 1024  # 10 MiB
WEB_IMPORT_MAX_REDIRECTS = 5
WEB_IMPORT_MAX_SKIPPED_REPORTED = 200
WEB_IMPORT_SNIPPET_CHARS = 320

# Logical file-type keys exposed on the API mapped to canonical MIME types.
FILE_TYPE_TO_MIMES: dict[str, frozenset[str]] = {
    "html": frozenset({"text/html", "application/xhtml+xml"}),
    "txt": frozenset({"text/plain"}),
    "md": frozenset({"text/markdown", "text/x-markdown"}),
    "pdf": frozenset({"application/pdf"}),
    "docx": frozenset({"application/vnd.openxmlformats-officedocument.wordprocessingml.document"}),
    "xml": frozenset(
        {
            "application/xml",
            "text/xml",
            "application/rss+xml",
            "application/atom+xml",
        }
    ),
}

MIME_TO_FILE_TYPE: dict[str, str] = {
    mime: file_type for file_type, mimes in FILE_TYPE_TO_MIMES.items() for mime in mimes
}

EXTENSION_TO_FILE_TYPE: dict[str, str] = {
    "html": "html",
    "htm": "html",
    "xhtml": "html",
    "txt": "txt",
    "text": "txt",
    "md": "md",
    "markdown": "md",
    "pdf": "pdf",
    "docx": "docx",
    "xml": "xml",
    "rss": "xml",
    "atom": "xml",
}

# Extensions that are unambiguously non-document assets (skipped before fetch).
NON_DOCUMENT_EXTENSIONS: frozenset[str] = frozenset(
    {
        "png",
        "jpg",
        "jpeg",
        "gif",
        "webp",
        "ico",
        "bmp",
        "svg",
        "css",
        "js",
        "mjs",
        "cjs",
        "map",
        "woff",
        "woff2",
        "ttf",
        "otf",
        "eot",
        "mp3",
        "mp4",
        "webm",
        "avi",
        "mov",
        "wav",
        "ogg",
        "zip",
        "tar",
        "gz",
        "bz2",
        "7z",
        "rar",
        "exe",
        "dmg",
        "pkg",
        "deb",
        "rpm",
        "iso",
        "bin",
    }
)

WEB_IMPORT_DEFAULT_ALLOWED_FILE_TYPES: frozenset[str] = frozenset(FILE_TYPE_TO_MIMES.keys())

# Query parameters known to be tracking noise (stripped during canonicalization).
_TRACKING_QUERY_EXACT = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "gbraid",
        "wbraid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "yclid",
        "_hsenc",
        "_hsmi",
        "ref_src",
        "ref_url",
        "igshid",
    }
)
_TRACKING_QUERY_PREFIXES = ("utm_", "pk_", "mtm_")

_DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
        "about",
        "all",
        "any",
        "find",
        "get",
        "how",
        "import",
        "pages",
        "page",
        "site",
        "web",
        "docs",
        "only",
    }
)

_DOC_AFFINITY_TERMS = frozenset(
    {
        "pdf",
        "report",
        "whitepaper",
        "manual",
        "handbook",
        "spec",
        "specification",
        "policy",
        "policies",
        "document",
        "documents",
        "guide",
        "paper",
        "brief",
        "datasheet",
        "contract",
        "filing",
        "download",
        "file",
        "files",
    }
)

_NON_CONTENT_TAGS = frozenset(
    {"script", "style", "noscript", "template", "svg", "iframe", "object", "embed"}
)
_IGNORED_LINK_RELS = frozenset(
    {
        "stylesheet",
        "icon",
        "shortcut",
        "apple-touch-icon",
        "preload",
        "prefetch",
        "preconnect",
        "dns-prefetch",
        "manifest",
        "modulepreload",
        "mask-icon",
    }
)
_BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "br",
        "li",
        "tr",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "section",
        "article",
        "header",
        "footer",
        "main",
        "aside",
        "blockquote",
        "pre",
    }
)
_NON_HTTP_LINK_PREFIXES = ("mailto:", "javascript:", "tel:", "data:", "blob:", "about:")


# --- Value objects ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WebImportBounds:
    """Validated bounds & scope policy governing one web-import crawl or commit."""

    max_depth: int
    max_pages: int
    max_bytes_per_page: int
    max_total_bytes: int
    same_origin_only: bool
    allowed_domains: frozenset[str]
    allowed_file_types: frozenset[str]
    respect_robots_txt: bool
    max_redirects: int = WEB_IMPORT_MAX_REDIRECTS
    timeout_seconds: float = 15.0

    @property
    def allowed_mimes(self) -> frozenset[str]:
        mimes: set[str] = set()
        for ft in self.allowed_file_types:
            mimes.update(FILE_TYPE_TO_MIMES.get(ft, frozenset()))
        return frozenset(mimes)


@dataclass(frozen=True, slots=True)
class ExtractedLink:
    """One outbound link extracted from an HTML/XML page."""

    url: str
    anchor_text: str
    title: str
    rel: str


@dataclass(frozen=True, slots=True)
class ParsedHtmlPage:
    """Pure extraction output for one HTML document."""

    title: str
    description: str
    text: str
    links: tuple[ExtractedLink, ...]


@dataclass(frozen=True, slots=True)
class DiscoveredWebItem:
    """One previewable page or downloadable document discovered by the crawler."""

    url: str
    final_url: str
    title: str
    content_type: str
    file_type: str
    size_bytes: int
    depth: int
    discovered_from: str | None
    redirect_chain: tuple[str, ...]
    relevance_score: float
    matched_terms: tuple[str, ...]
    snippet: str
    content_sha256: str
    link_count: int
    render_mode: Literal["static"] = "static"


@dataclass(frozen=True, slots=True)
class SkippedWebUrl:
    """A candidate URL that was intentionally not fetched or excluded."""

    url: str
    reason: str
    detail: str
    depth: int
    discovered_from: str | None


@dataclass(frozen=True, slots=True)
class FailedWebUrl:
    """A non-seed URL that passed policy checks but failed during fetch/parse."""

    url: str
    code: str
    detail: str
    depth: int
    discovered_from: str | None


@dataclass(frozen=True, slots=True)
class WebImportStats:
    """Bounded discovery progress and budget telemetry."""

    seed_count: int
    fetched_pages: int
    discovered_items: int
    skipped_count: int
    failed_count: int
    total_bytes_fetched: int
    max_depth_reached: int
    budget_exhausted: bool
    budget_exhausted_reason: str | None
    cancelled: bool
    mode: Literal["goal_directed", "deterministic"]


@dataclass(frozen=True, slots=True)
class WebImportDiscoveryResult:
    """Complete preview output returned by ``POST /api/v1/web-imports/discover``."""

    items: tuple[DiscoveredWebItem, ...]
    skipped: tuple[SkippedWebUrl, ...]
    failures: tuple[FailedWebUrl, ...]
    stats: WebImportStats


@dataclass(frozen=True, slots=True)
class CommittedWebItem:
    """One selected URL committed into the caller's Collection/Space."""

    url: str
    final_url: str
    document_id: UUID
    filename: str
    title: str
    content_type: str
    size_bytes: int
    status: Literal["created", "updated", "unchanged"]
    content_sha256: str


@dataclass(frozen=True, slots=True)
class WebImportCommitResult:
    """Outcome returned by ``POST /api/v1/web-imports/commit``."""

    collection_id: UUID
    imported: tuple[CommittedWebItem, ...]
    failed: tuple[FailedWebUrl, ...]
    skipped_duplicates: int
    total_bytes_imported: int


# --- URL & domain policy helpers --------------------------------------------


def normalize_domain(raw: str) -> str:
    """Validate and normalize a bare hostname for ``allowed_domains``.

    Rejects schemes, paths, ports, wildcards, whitespace, or invalid labels so
    malformed allowlist entries fail closed (422) rather than silently matching
    unexpected hosts.
    """
    cleaned = raw.strip().lower().rstrip(".")
    if not cleaned or len(cleaned) > 253:
        raise ValueError(f"invalid domain {raw!r}")
    if any(ch in cleaned for ch in ("/", ":", " ", "?", "#", "@", "*")):
        raise ValueError(f"domain {raw!r} must be a bare hostname without scheme, port, or path")
    labels = cleaned.split(".")
    if any(not _DOMAIN_LABEL_RE.fullmatch(label) for label in labels):
        raise ValueError(f"domain {raw!r} contains invalid hostname labels")
    return cleaned


def normalize_file_types(raw_types: tuple[str, ...] | list[str] | None) -> frozenset[str]:
    """Validate requested logical file-type keys against the supported allowlist."""
    if raw_types is None:
        return WEB_IMPORT_DEFAULT_ALLOWED_FILE_TYPES
    normalized: set[str] = set()
    for item in raw_types:
        key = item.strip().lower().lstrip(".")
        if key not in FILE_TYPE_TO_MIMES:
            raise ValueError(
                f"unsupported file type {item!r}; allowed: {sorted(FILE_TYPE_TO_MIMES)}"
            )
        normalized.add(key)
    if not normalized:
        raise ValueError("allowed_file_types must contain at least one file type")
    return frozenset(normalized)


def canonicalize_url(raw_url: str) -> str:
    """Normalize a URL for deterministic cycle detection and duplicate collapse.

    * lowercases scheme and hostname;
    * strips default ports (``:80`` for http, ``:443`` for https);
    * removes fragments (``#...``) and userinfo (never preserved in provenance);
    * resolves dot-segments in the path and trims trailing slashes on non-root paths;
    * strips known tracking parameters (``utm_*``, ``fbclid``, ``gclid``, …) and
      sorts remaining query parameters.
    """
    parts = urlsplit(raw_url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    if ":" in host and not host.startswith("["):
        netloc = f"[{host}]"
    else:
        netloc = host
    if port is not None:
        netloc = f"{netloc}:{port}"

    raw_path = parts.path or "/"
    norm_path = posixpath.normpath(raw_path)
    if not norm_path.startswith("/"):
        norm_path = "/" + norm_path
    # normpath turns "//foo" into "//foo" in POSIX; collapse leading double slash.
    while norm_path.startswith("//"):
        norm_path = norm_path[1:]
    if norm_path != "/" and norm_path.endswith("/"):
        norm_path = norm_path.rstrip("/")

    kept_params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_QUERY_EXACT
        and not k.lower().startswith(_TRACKING_QUERY_PREFIXES)
    ]
    kept_params.sort()
    query = urlencode(kept_params, doseq=True)
    return urlunsplit((scheme, netloc, norm_path, query, ""))


def url_origin(url: str) -> tuple[str, str, int]:
    """Return ``(scheme, host, effective_port)`` for strict same-origin comparison."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def is_url_in_scope(
    url: str,
    *,
    seed_origins: frozenset[tuple[str, str, int]],
    seed_hosts: frozenset[str],
    allowed_domains: frozenset[str],
    same_origin_only: bool,
) -> bool:
    """True when ``url`` stays within the seed origin(s) or explicit domain allowlist."""
    origin = url_origin(url)
    host = origin[1]
    if not host:
        return False
    if origin in seed_origins:
        return True
    if not same_origin_only and host in seed_hosts:
        return True
    for domain in allowed_domains:
        if host == domain:
            return True
        if not same_origin_only and host.endswith(f".{domain}"):
            return True
    return False


def url_path_extension(url: str) -> str:
    """Return the lowercased file extension of a URL path, or ``""`` if none."""
    path = urlsplit(url).path
    last = path.rsplit("/", 1)[-1]
    if "." not in last:
        return ""
    ext = last.rsplit(".", 1)[-1].lower()
    if len(ext) > 12 or not ext.isalnum():
        return ""
    return ext


def infer_file_type(content_type: str, url: str) -> str | None:
    """Resolve the logical file type from Content-Type (with safe extension fallback)."""
    bare = content_type.split(";", 1)[0].strip().lower()
    if bare in MIME_TO_FILE_TYPE:
        return MIME_TO_FILE_TYPE[bare]
    if bare in ("", "application/octet-stream", "binary/octet-stream"):
        ext = url_path_extension(url)
        return EXTENSION_TO_FILE_TYPE.get(ext)
    return None


def looks_like_disallowed_asset(url: str, *, allowed_file_types: frozenset[str]) -> bool:
    """Fast pre-fetch filter to skip obvious images/media/archives before network I/O."""
    ext = url_path_extension(url)
    if not ext:
        return False
    if ext in NON_DOCUMENT_EXTENSIONS:
        return True
    mapped = EXTENSION_TO_FILE_TYPE.get(ext)
    if mapped is not None and mapped not in allowed_file_types:
        return True
    return False


# --- HTML text + link extraction --------------------------------------------


def _normalize_ws(text: str) -> str:
    collapsed = _WS_RUN.sub(" ", text)
    collapsed = _BLANK_LINES.sub("\n\n", collapsed)
    return "\n".join(line.strip() for line in collapsed.splitlines()).strip()


class _HtmlLinkAndTextParser(HTMLParser):
    """Extract clean readable text, title, meta description, and outbound links."""

    def __init__(self, *, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._parts: list[str] = []
        self._skip_depth = 0
        self._in_title = False
        self._title_parts: list[str] = []
        self.description: str = ""

        # Active anchor capture
        self._in_anchor = False
        self._anchor_href: str = ""
        self._anchor_title: str = ""
        self._anchor_rel: str = ""
        self._anchor_text_parts: list[str] = []

        self.links: list[ExtractedLink] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag_l == "base" and attr_map.get("href"):
            self._base_url = urljoin(self._base_url, attr_map["href"].strip())
            return

        if tag_l in _NON_CONTENT_TAGS:
            self._skip_depth += 1
            return

        if self._skip_depth > 0:
            return

        if tag_l == "title":
            self._in_title = True
        elif tag_l == "meta":
            name = attr_map.get("name", "").strip().lower()
            prop = attr_map.get("property", "").strip().lower()
            if name == "description" or prop == "og:description":
                content = attr_map.get("content", "").strip()
                if content and not self.description:
                    self.description = content
        elif tag_l == "a":
            href = attr_map.get("href", "").strip()
            if href:
                self._in_anchor = True
                self._anchor_href = href
                self._anchor_title = (
                    attr_map.get("title") or attr_map.get("aria-label") or ""
                ).strip()
                self._anchor_rel = attr_map.get("rel", "").strip().lower()
                self._anchor_text_parts = []
        elif tag_l in ("area", "link"):
            href = attr_map.get("href", "").strip()
            rel = attr_map.get("rel", "").strip().lower()
            rel_tokens = set(rel.split())
            if href and not (rel_tokens & _IGNORED_LINK_RELS):
                if tag_l == "area" or (rel_tokens & {"alternate", "canonical", "next"}):
                    self._record_link(
                        href=href,
                        anchor_text=(attr_map.get("alt") or "").strip(),
                        title=attr_map.get("title", "").strip(),
                        rel=rel,
                    )

        if tag_l in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _NON_CONTENT_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if tag_l == "title":
            self._in_title = False
        elif tag_l == "a" and self._in_anchor:
            self._record_link(
                href=self._anchor_href,
                anchor_text=" ".join(self._anchor_text_parts),
                title=self._anchor_title,
                rel=self._anchor_rel,
            )
            self._in_anchor = False
            self._anchor_href = ""
            self._anchor_title = ""
            self._anchor_rel = ""
            self._anchor_text_parts = []
        if tag_l in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self._title_parts.append(data)
            return
        self._parts.append(data)
        if self._in_anchor:
            self._anchor_text_parts.append(data)

    def _record_link(self, *, href: str, anchor_text: str, title: str, rel: str) -> None:
        stripped = href.strip()
        if not stripped or stripped.startswith("#"):
            return
        lowered = stripped.lower()
        if lowered.startswith(_NON_HTTP_LINK_PREFIXES):
            return
        resolved = urljoin(self._base_url, stripped)
        self.links.append(
            ExtractedLink(
                url=resolved,
                anchor_text=_normalize_ws(anchor_text),
                title=_normalize_ws(title),
                rel=rel,
            )
        )

    @property
    def title(self) -> str:
        return _normalize_ws("".join(self._title_parts))

    @property
    def text(self) -> str:
        return _normalize_ws("".join(self._parts))


def extract_html_document(html: str, *, base_url: str) -> ParsedHtmlPage:
    """Extract clean readable text and resolved outbound links from HTML."""
    parser = _HtmlLinkAndTextParser(base_url=base_url)
    parser.feed(html)
    parser.close()
    return ParsedHtmlPage(
        title=parser.title,
        description=_normalize_ws(parser.description),
        text=parser.text,
        links=tuple(parser.links),
    )


def build_snippet(
    text: str, *, description: str = "", max_chars: int = WEB_IMPORT_SNIPPET_CHARS
) -> str:
    """Return a compact preview snippet from extracted text or meta description."""
    candidate = _normalize_ws(description or text)
    if len(candidate) <= max_chars:
        return candidate
    cut = candidate[: max_chars - 1].rsplit(" ", 1)[0].rstrip()
    return f"{cut}…" if cut else candidate[:max_chars]


# --- Goal-directed vs deterministic scoring ---------------------------------


def tokenize_goal(goal: str | None) -> tuple[str, ...]:
    """Extract deduplicated lowercase content tokens from an optional goal prompt."""
    if not goal or not goal.strip():
        return ()
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _TOKEN_RE.findall(goal.lower()):
        if match in _STOPWORDS or match in seen:
            continue
        seen.add(match)
        tokens.append(match)
    return tuple(tokens)


class GoalScorer:
    """Pure, deterministic relevance scorer for frontier prioritization & ranking.

    Zero LLM cost: runs locally over anchor text, link titles, URL path tokens,
    and extracted page text. When ``goal`` is blank, operates in deterministic
    breadth-first mode so callers and tests can compare goal-directed relevance
    and fetch efficiency against deterministic traversal.
    """

    def __init__(self, goal: str | None) -> None:
        self._goal = (goal or "").strip()
        self._terms = tokenize_goal(self._goal)
        self._wants_docs = bool(set(self._terms) & _DOC_AFFINITY_TERMS)

    @property
    def is_goal_directed(self) -> bool:
        return bool(self._terms)

    @property
    def terms(self) -> tuple[str, ...]:
        return self._terms

    def score_link(
        self,
        *,
        url: str,
        anchor_text: str,
        title: str,
        depth: int,
    ) -> tuple[float, tuple[str, ...]]:
        """Pre-fetch priority score in ``[0.0, 1.0]`` for a candidate link."""
        if not self._terms:
            return round(1.0 / (1.0 + depth), 4), ()

        path_tokens = set(_TOKEN_RE.findall(urlsplit(url).path.lower()))
        anchor_tokens = set(_TOKEN_RE.findall(anchor_text.lower()))
        title_tokens = set(_TOKEN_RE.findall(title.lower()))
        combined_text = f"{anchor_text} {title} {urlsplit(url).path}".lower()

        matched: list[str] = []
        raw_points = 0.0
        max_points = float(len(self._terms)) * 3.0

        for term in self._terms:
            term_points = 0.0
            if term in anchor_tokens or term in anchor_text.lower():
                term_points = max(term_points, 3.0)
            if term in path_tokens or term in urlsplit(url).path.lower():
                term_points = max(term_points, 2.5)
            if term in title_tokens or term in title.lower():
                term_points = max(term_points, 2.0)
            if term_points == 0.0 and term in combined_text:
                term_points = 1.5
            if term_points > 0.0:
                matched.append(term)
                raw_points += term_points

        base_score = raw_points / max_points if max_points > 0 else 0.0
        ext = url_path_extension(url)
        if self._wants_docs and ext in ("pdf", "md", "docx", "txt"):
            base_score = min(1.0, base_score + 0.15)
        depth_factor = 1.0 / (1.0 + 0.12 * depth)
        return round(min(1.0, base_score * depth_factor), 4), tuple(matched)

    def score_page(
        self,
        *,
        url: str,
        title: str,
        text: str,
        file_type: str,
        depth: int,
    ) -> tuple[float, tuple[str, ...]]:
        """Post-fetch relevance score in ``[0.0, 1.0]`` for a fetched resource."""
        if not self._terms:
            return round(1.0 / (1.0 + depth), 4), ()

        title_l = title.lower()
        path_l = urlsplit(url).path.lower()
        body_l = text[:20_000].lower()

        matched: list[str] = []
        weighted_sum = 0.0
        max_per_term = 5.0

        for term in self._terms:
            pts = 0.0
            if term in title_l:
                pts += 2.5
            if term in path_l:
                pts += 1.0
            body_hits = body_l.count(term)
            if body_hits > 0:
                # Diminishing-returns term frequency saturation.
                pts += min(1.5, 0.6 + 0.3 * min(body_hits, 3))
            if pts > 0.0:
                matched.append(term)
                weighted_sum += min(max_per_term, pts)

        coverage = len(matched) / len(self._terms)
        density = weighted_sum / (len(self._terms) * max_per_term)
        score = 0.55 * coverage + 0.45 * density
        if self._wants_docs and file_type in ("pdf", "md", "docx", "txt"):
            score = min(1.0, score + 0.08)
        depth_factor = 1.0 / (1.0 + 0.08 * depth)
        return round(min(1.0, score * depth_factor), 4), tuple(matched)


__all__ = [
    "CommittedWebItem",
    "DiscoveredWebItem",
    "EXTENSION_TO_FILE_TYPE",
    "ExtractedLink",
    "FILE_TYPE_TO_MIMES",
    "FailedWebUrl",
    "GoalScorer",
    "MIME_TO_FILE_TYPE",
    "NON_DOCUMENT_EXTENSIONS",
    "ParsedHtmlPage",
    "SkippedWebUrl",
    "WEB_IMPORT_DEFAULT_ALLOWED_FILE_TYPES",
    "WEB_IMPORT_DEFAULT_MAX_BYTES_PER_PAGE",
    "WEB_IMPORT_DEFAULT_MAX_DEPTH",
    "WEB_IMPORT_DEFAULT_MAX_PAGES",
    "WEB_IMPORT_DEFAULT_MAX_TOTAL_BYTES",
    "WEB_IMPORT_MAX_REDIRECTS",
    "WEB_IMPORT_MAX_SEEDS",
    "WEB_IMPORT_MAX_SKIPPED_REPORTED",
    "WebImportBounds",
    "WebImportCommitResult",
    "WebImportDiscoveryResult",
    "WebImportStats",
    "build_snippet",
    "canonicalize_url",
    "extract_html_document",
    "infer_file_type",
    "is_url_in_scope",
    "looks_like_disallowed_asset",
    "normalize_domain",
    "normalize_file_types",
    "tokenize_goal",
    "url_origin",
    "url_path_extension",
]
