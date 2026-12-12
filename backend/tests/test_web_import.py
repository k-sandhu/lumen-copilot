"""Unit, crawler, SSRF, and API tests for bounded, goal-directed web imports (#958).

Covers spec 0054 and spec 0004 invariants (INV-1..INV-8):
* Pure domain: URL canonicalization, HTML script/style/tracking stripping,
  link extraction, domain scope policy, goal scoring;
* Bounded crawler: depth/page/per-page-byte/total-byte limits, duplicate links,
  cycles, redirects, linked PDF/MD/TXT documents, robots.txt, partial failures,
  cancellation, goal-directed vs deterministic relevance comparison;
* SSRF defense: seed URLs, DNS-resolved private/IMDS/loopback IPs, 302 redirects
  to 127.0.0.1 / 169.254.169.254 / 10.0.0.1, child links to private IPs,
  cross-domain escape blocked;
* API + persistence + security negatives:
  - preview discover + commit selected into authorized Collection/Space;
  - repeat import without duplicate documents (unchanged + in-place update);
  - cross-tenant Collection -> 404 + durable permission.denied (INV-1);
  - same-tenant other-owner Collection -> 404 + durable permission.denied (INV-2);
  - missing/invalid token -> 401 (INV-4);
  - wrong role (security-only) -> 403 + durable permission.denied (INV-5);
  - audit events web_import.discovered & web_import.committed (INV-6);
  - malformed input & over-ceiling bounds -> 422 (INV-8).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import (
    get_db_session,
    get_object_store_dep,
    get_web_import_http_client_dep,
)
from app.auth import hash_password
from app.core.errors import NotFoundError
from app.db.repositories import (
    AuditEventRepository,
    CollectionRepository,
    DocumentRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.audit import AuditAction
from app.domain.entities import Role
from app.domain.web_import import (
    GoalScorer,
    WebImportBounds,
    canonicalize_url,
    extract_html_document,
    is_url_in_scope,
    normalize_domain,
    url_origin,
)
from app.main import create_app
from app.services.web_import import BoundedWebCrawler
from app.storage.keys import assert_key_owned_by, build_key
from app.storage.object_store import StoredObject
from tests._audit_helpers import RecordingDurableAuditTransactions
from tests._db_helpers import copy_sqlite_schema

import app.db.models  # noqa: F401  isort: skip

_PASSWORD = "devpassword"
_PUBLIC_IP = "93.184.216.34"


class FakeObjectStore:
    """Offline in-memory ObjectStore double."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.meta: dict[str, str] = {}

    async def put(
        self, tenant_id: str, data: bytes, content_type: str, filename: str
    ) -> StoredObject:
        key = build_key(tenant_id, data, filename)
        self.objects[key] = data
        self.meta[key] = content_type
        return StoredObject(
            key=key,
            sha256=key.split("/")[1],
            size_bytes=len(data),
            content_type=content_type,
        )

    async def get(self, tenant_id: str, key: str) -> bytes:
        assert_key_owned_by(key, tenant_id)
        if key not in self.objects:
            raise NotFoundError("object not found", code="object_not_found")
        return self.objects[key]

    async def delete(self, tenant_id: str, key: str) -> None:
        assert_key_owned_by(key, tenant_id)
        self.objects.pop(key, None)


def _mock_transport(
    routes: dict[tuple[str, str], httpx.Response],
    *,
    request_log: list[tuple[str, str]] | None = None,
) -> httpx.MockTransport:
    """Build an offline MockTransport keyed by ``(Host header, path+query)``.

    Because ``fetch_bounded_resource`` pins the request URL to the validated IP
    and preserves the original host in the ``Host`` header, keying on ``Host`` +
    ``raw_path`` exercises the real IP-pinning path end-to-end offline.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.headers.get("host", request.url.netloc.decode("ascii")).lower()
        path = request.url.raw_path.decode("ascii")
        if request_log is not None:
            request_log.append((host, path))
        resp = routes.get((host, path))
        if resp is not None:
            return resp
        return httpx.Response(404, text="Not Found", headers={"content-type": "text/plain"})

    return httpx.MockTransport(handler)


def _html_response(body: str, *, status: int = 200) -> httpx.Response:
    return httpx.Response(status, text=body, headers={"content-type": "text/html; charset=utf-8"})


def _redirect_response(location: str, *, status: int = 302) -> httpx.Response:
    return httpx.Response(status, headers={"location": location})


def _stub_public_dns(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str] | None = None
) -> None:
    """Stub ``app.net.egress.resolve_safe_ip`` offline while preserving real IP checks."""
    from app.net import egress

    real_resolve = egress.resolve_safe_ip
    mapping = overrides or {}

    def _fake_resolve(host: str) -> str:
        lowered = host.lower()
        if lowered in mapping:
            target = mapping[lowered]
            return real_resolve(target)
        # IP literals pass straight to the real range checker!
        try:
            import ipaddress

            ipaddress.ip_address(lowered)
        except ValueError:
            return _PUBLIC_IP
        return real_resolve(lowered)

    monkeypatch.setattr(egress, "resolve_safe_ip", _fake_resolve)


# ---------------------------------------------------------------------------
# 1. Pure domain unit tests
# ---------------------------------------------------------------------------


def test_canonicalize_url_strips_tracking_fragments_and_default_ports() -> None:
    assert (
        canonicalize_url(
            "HTTPS://Docs.Example.com:443/guide/../security/index.html/?utm_source=x&b=2&fbclid=123&a=1#top"
        )
        == "https://docs.example.com/security/index.html?a=1&b=2"
    )
    assert canonicalize_url("http://example.com:80/") == "http://example.com/"
    assert canonicalize_url("http://example.com:8080/a/") == "http://example.com:8080/a"


def test_extract_html_strips_scripts_styles_and_extracts_clean_links() -> None:
    html = """
    <html>
      <head>
        <title>Security Architecture</title>
        <meta name="description" content="Zero-trust controls overview" />
        <style>body { color: red; }</style>
        <script>alert('xss'); var tracker = 'evil';</script>
      </head>
      <body>
        <h1>Security Guide</h1>
        <p>Read the <a href="/docs/soc2.pdf" title="SOC2 Report">SOC 2 compliance PDF</a>.</p>
        <a href="mailto:sec@example.com">Email</a>
        <a href="javascript:void(0)">JS</a>
        <a href="#section-1">Anchor</a>
        <noscript>Enable JS</noscript>
        <svg><text>SVG Noise</text></svg>
      </body>
    </html>
    """
    parsed = extract_html_document(html, base_url="https://docs.example.com/overview")
    assert parsed.title == "Security Architecture"
    assert parsed.description == "Zero-trust controls overview"
    assert "alert" not in parsed.text
    assert "color: red" not in parsed.text
    assert "SVG Noise" not in parsed.text
    assert "Security Guide" in parsed.text
    assert len(parsed.links) == 1
    assert parsed.links[0].url == "https://docs.example.com/docs/soc2.pdf"
    assert parsed.links[0].anchor_text == "SOC 2 compliance PDF"
    assert parsed.links[0].title == "SOC2 Report"


def test_domain_scope_and_normalization() -> None:
    assert normalize_domain("Docs.Example.COM.") == "docs.example.com"
    with pytest.raises(ValueError):
        normalize_domain("https://example.com")
    with pytest.raises(ValueError):
        normalize_domain("*.example.com")

    seed_origins = frozenset({url_origin("https://docs.example.com/start")})
    seed_hosts = frozenset({"docs.example.com"})
    assert is_url_in_scope(
        "https://docs.example.com/page",
        seed_origins=seed_origins,
        seed_hosts=seed_hosts,
        allowed_domains=frozenset(),
        same_origin_only=True,
    )
    assert not is_url_in_scope(
        "https://evil.example.net/page",
        seed_origins=seed_origins,
        seed_hosts=seed_hosts,
        allowed_domains=frozenset(),
        same_origin_only=True,
    )
    assert is_url_in_scope(
        "https://cdn.example.com/report.pdf",
        seed_origins=seed_origins,
        seed_hosts=seed_hosts,
        allowed_domains=frozenset({"cdn.example.com"}),
        same_origin_only=True,
    )


def test_goal_scorer_prioritizes_matching_links_and_documents() -> None:
    scorer = GoalScorer("Find compliance audit PDF reports")
    s_high, terms_high = scorer.score_link(
        url="https://docs.example.com/compliance/audit-report.pdf",
        anchor_text="Annual Compliance Audit Report PDF",
        title="Compliance PDF",
        depth=1,
    )
    s_low, terms_low = scorer.score_link(
        url="https://docs.example.com/blog/company-picnic",
        anchor_text="Summer Picnic Photos",
        title="Culture",
        depth=1,
    )
    assert s_high > s_low
    assert "compliance" in terms_high
    assert terms_low == ()


# ---------------------------------------------------------------------------
# 2. Bounded crawler tests (depth, pages, bytes, cycles, robots, goal vs BFS)
# ---------------------------------------------------------------------------


def _default_bounds(**overrides: object) -> WebImportBounds:
    base: dict[str, object] = {
        "max_depth": 2,
        "max_pages": 10,
        "max_bytes_per_page": 1024 * 1024,
        "max_total_bytes": 5 * 1024 * 1024,
        "same_origin_only": True,
        "allowed_domains": frozenset(),
        "allowed_file_types": frozenset({"html", "txt", "md", "pdf", "docx", "xml"}),
        "respect_robots_txt": True,
    }
    base.update(overrides)
    return WebImportBounds(**base)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_crawler_enforces_depth_page_and_byte_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_public_dns(monkeypatch)
    routes = {
        ("docs.example.com", "/"): _html_response(
            """<html><head><title>Root</title></head><body>
            <a href="/d1a">D1A</a>
            <a href="/d1b">D1B</a>
            </body></html>"""
        ),
        ("docs.example.com", "/d1a"): _html_response(
            """<html><head><title>D1A</title></head><body>
            <a href="/d2">D2</a>
            </body></html>"""
        ),
        ("docs.example.com", "/d1b"): _html_response(
            """<html><head><title>D1B</title></head><body>Leaf B</body></html>"""
        ),
        ("docs.example.com", "/d2"): _html_response(
            """<html><head><title>D2</title></head><body>Deep page</body></html>"""
        ),
    }

    async with httpx.AsyncClient(transport=_mock_transport(routes)) as client:
        crawler = BoundedWebCrawler(user_agent="LumenTest/1.0", http_client=client)

        # Depth limit = 1 skips /d2 with depth_exceeded
        res_depth = await crawler.discover(
            seed_urls=["https://docs.example.com/"],
            goal=None,
            bounds=_default_bounds(max_depth=1, max_pages=10, respect_robots_txt=False),
        )
        urls = {item.final_url for item in res_depth.items}
        assert urls == {
            "https://docs.example.com/",
            "https://docs.example.com/d1a",
            "https://docs.example.com/d1b",
        }
        assert any(s.reason == "depth_exceeded" and "/d2" in s.url for s in res_depth.skipped)

        # Page limit = 2 halts crawl cleanly with budget_exhausted
        res_pages = await crawler.discover(
            seed_urls=["https://docs.example.com/"],
            goal=None,
            bounds=_default_bounds(max_depth=2, max_pages=2, respect_robots_txt=False),
        )
        assert res_pages.stats.fetched_pages == 2
        assert res_pages.stats.budget_exhausted is True
        assert res_pages.stats.budget_exhausted_reason == "max_pages"
        assert any(s.reason == "page_budget_exceeded" for s in res_pages.skipped)

        # Byte limit: oversized single page skipped; total byte cap halts crawl
        routes_bytes = {
            ("docs.example.com", "/"): _html_response(
                '<html><body><a href="/huge">Huge</a><a href="/small">Small</a></body></html>'
            ),
            ("docs.example.com", "/huge"): _html_response(
                "<html><body>" + "A" * 5000 + "</body></html>"
            ),
            ("docs.example.com", "/small"): _html_response(
                "<html><body>" + "B" * 200 + "</body></html>"
            ),
        }
        async with httpx.AsyncClient(transport=_mock_transport(routes_bytes)) as b_client:
            b_crawler = BoundedWebCrawler(user_agent="LumenTest/1.0", http_client=b_client)
            res_per_page = await b_crawler.discover(
                seed_urls=["https://docs.example.com/"],
                goal=None,
                bounds=_default_bounds(
                    max_depth=1,
                    max_pages=5,
                    max_bytes_per_page=1024,
                    max_total_bytes=4096,
                    respect_robots_txt=False,
                ),
            )
            assert any(
                s.reason == "page_size_exceeded" and "/huge" in s.url for s in res_per_page.skipped
            )
            assert any(i.final_url == "https://docs.example.com/small" for i in res_per_page.items)

            res_total = await b_crawler.discover(
                seed_urls=["https://docs.example.com/"],
                goal=None,
                bounds=_default_bounds(
                    max_depth=1,
                    max_pages=5,
                    max_bytes_per_page=1024,
                    max_total_bytes=120,
                    respect_robots_txt=False,
                ),
            )
            assert res_total.stats.budget_exhausted is True
            assert res_total.stats.budget_exhausted_reason == "max_total_bytes"


@pytest.mark.asyncio
async def test_crawler_handles_cycles_duplicates_redirects_documents_and_robots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_public_dns(monkeypatch)
    log: list[tuple[str, str]] = []
    routes = {
        ("docs.example.com", "/robots.txt"): httpx.Response(
            200,
            text="User-agent: *\nDisallow: /private/\n",
            headers={"content-type": "text/plain"},
        ),
        ("docs.example.com", "/start"): _html_response(
            """<html><head><title>Start</title></head><body>
            <a href="/start?utm_source=email">Self duplicate</a>
            <a href="/cycle">Cycle page</a>
            <a href="/alias">Redirect alias</a>
            <a href="/private/secret">Private blocked by robots</a>
            <a href="/guide.pdf">Architecture PDF</a>
            <a href="/notes.md">Release Notes</a>
            <a href="/missing">Broken link</a>
            </body></html>"""
        ),
        ("docs.example.com", "/cycle"): _html_response(
            """<html><head><title>Cycle</title></head><body>
            <a href="/start">Back to start</a>
            </body></html>"""
        ),
        ("docs.example.com", "/alias"): _redirect_response("/cycle"),
        ("docs.example.com", "/private/secret"): _html_response("<html><body>Secret</body></html>"),
        ("docs.example.com", "/guide.pdf"): httpx.Response(
            200,
            content=b"%PDF-1.4 synthetic pdf payload",
            headers={"content-type": "application/pdf"},
        ),
        ("docs.example.com", "/notes.md"): httpx.Response(
            200,
            text="# Release Notes\nAll systems green.",
            headers={"content-type": "text/markdown"},
        ),
        ("docs.example.com", "/missing"): httpx.Response(404, text="nope"),
    }

    async with httpx.AsyncClient(transport=_mock_transport(routes, request_log=log)) as client:
        crawler = BoundedWebCrawler(user_agent="LumenTest/1.0", http_client=client)
        result = await crawler.discover(
            seed_urls=["https://docs.example.com/start"],
            goal="architecture PDF and release notes",
            bounds=_default_bounds(max_depth=2, max_pages=10, respect_robots_txt=True),
        )

    final_urls = [item.final_url for item in result.items]
    assert len(final_urls) == len(set(final_urls))  # no duplicate items
    assert "https://docs.example.com/guide.pdf" in final_urls
    assert "https://docs.example.com/notes.md" in final_urls
    assert "https://docs.example.com/private/secret" not in final_urls
    assert ("docs.example.com", "/private/secret") not in log  # robots.txt respected before fetch!
    assert any(s.reason == "robots_disallowed" for s in result.skipped)
    assert any(s.reason == "duplicate" for s in result.skipped)
    assert any(f.url.endswith("/missing") and f.code == "fetch_failed" for f in result.failures)

    pdf_item = next(i for i in result.items if i.final_url.endswith("/guide.pdf"))
    assert pdf_item.file_type == "pdf"
    assert pdf_item.content_type == "application/pdf"


@pytest.mark.asyncio
async def test_goal_directed_outperforms_deterministic_under_tight_page_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_public_dns(monkeypatch)
    # Hub lists 5 unrelated links FIRST, then 2 highly relevant security/compliance links LAST.
    routes = {
        ("docs.example.com", "/"): _html_response(
            """<html><head><title>Portal</title></head><body>
            <a href="/news-1">Company Picnic 1</a>
            <a href="/news-2">Company Picnic 2</a>
            <a href="/news-3">Company Picnic 3</a>
            <a href="/news-4">Company Picnic 4</a>
            <a href="/security-policy">SOC2 Security Compliance Policy</a>
            <a href="/encryption-whitepaper.pdf">Encryption Architecture PDF</a>
            </body></html>"""
        ),
        ("docs.example.com", "/news-1"): _html_response(
            "<html><title>Picnic 1</title><body>Fun</body></html>"
        ),
        ("docs.example.com", "/news-2"): _html_response(
            "<html><title>Picnic 2</title><body>Fun</body></html>"
        ),
        ("docs.example.com", "/news-3"): _html_response(
            "<html><title>Picnic 3</title><body>Fun</body></html>"
        ),
        ("docs.example.com", "/news-4"): _html_response(
            "<html><title>Picnic 4</title><body>Fun</body></html>"
        ),
        ("docs.example.com", "/security-policy"): _html_response(
            "<html><title>SOC2 Security Compliance</title>"
            "<body>Encryption and audit controls.</body></html>"
        ),
        ("docs.example.com", "/encryption-whitepaper.pdf"): httpx.Response(
            200,
            content=b"%PDF-1.4 encryption whitepaper",
            headers={"content-type": "application/pdf"},
        ),
    }

    bounds = _default_bounds(max_depth=1, max_pages=3, respect_robots_txt=False)
    async with httpx.AsyncClient(transport=_mock_transport(routes)) as client:
        crawler = BoundedWebCrawler(user_agent="LumenTest/1.0", http_client=client)
        goal_res = await crawler.discover(
            seed_urls=["https://docs.example.com/"],
            goal="SOC2 security compliance encryption PDF",
            bounds=bounds,
        )
        det_res = await crawler.discover(
            seed_urls=["https://docs.example.com/"],
            goal=None,
            bounds=bounds,
        )

    assert goal_res.stats.mode == "goal_directed"
    assert det_res.stats.mode == "deterministic"
    # Same cost (3 pages fetched), but goal-directed captured both target resources!
    assert goal_res.stats.fetched_pages == det_res.stats.fetched_pages == 3
    goal_urls = {i.final_url for i in goal_res.items}
    det_urls = {i.final_url for i in det_res.items}
    assert "https://docs.example.com/security-policy" in goal_urls
    assert "https://docs.example.com/encryption-whitepaper.pdf" in goal_urls
    assert "https://docs.example.com/security-policy" not in det_urls


@pytest.mark.asyncio
async def test_crawler_supports_cooperative_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_public_dns(monkeypatch)
    cancel_event = asyncio.Event()
    cancel_event.set()
    routes = {("docs.example.com", "/"): _html_response("<html><body>Hi</body></html>")}
    async with httpx.AsyncClient(transport=_mock_transport(routes)) as client:
        crawler = BoundedWebCrawler(user_agent="LumenTest/1.0", http_client=client)
        res = await crawler.discover(
            seed_urls=["https://docs.example.com/"],
            goal=None,
            bounds=_default_bounds(respect_robots_txt=False),
            cancel_event=cancel_event,
        )
    assert res.stats.cancelled is True
    assert res.stats.fetched_pages == 0


# ---------------------------------------------------------------------------
# 3. API integration, SSRF negatives, RBAC, tenant isolation & audit trail
# ---------------------------------------------------------------------------


class _Seeded:
    def __init__(self, *, tenant_a: uuid.UUID, tenant_b: uuid.UUID) -> None:
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b
        self.alice_email = "alice@acme.test"
        self.bob_email = "bob@acme.test"
        self.sec_email = "sec@acme.test"
        self.carol_email = "carol@globex.test"


@pytest_asyncio.fixture
async def sessionmaker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(copy_sqlite_schema)
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with factory() as seed:
            tenant_a = await TenantRepository(seed).create(name="Acme")
            tenant_b = await TenantRepository(seed).create(name="Globex")
            await UserRepository(seed, tenant_a.id).create(
                email="alice@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            await UserRepository(seed, tenant_a.id).create(
                email="bob@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            await UserRepository(seed, tenant_a.id).create(
                email="sec@acme.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.SECURITY],
            )
            await UserRepository(seed, tenant_b.id).create(
                email="carol@globex.test",
                password_hash=hash_password(_PASSWORD),
                roles=[Role.MEMBER],
            )
            await seed.commit()
        factory.seeded = _Seeded(tenant_a=tenant_a.id, tenant_b=tenant_b.id)  # type: ignore[attr-defined]
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def seeded(sessionmaker: async_sessionmaker[AsyncSession]) -> _Seeded:
    return sessionmaker.seeded  # type: ignore[attr-defined, no-any-return]


@pytest.fixture(autouse=True)
def capture_ingestion_enqueues(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    enqueued: list[tuple[uuid.UUID, uuid.UUID]] = []
    monkeypatch.setattr(
        "app.tasks.enqueue_ingestion",
        lambda tid, did: enqueued.append((tid, did)),
    )
    monkeypatch.setattr(
        "app.services.web_import.service._dispatch_off_loop",
        lambda fn, *, name: fn(),
    )
    return enqueued


@pytest.fixture
def fake_store() -> FakeObjectStore:
    return FakeObjectStore()


def _make_app(
    sessionmaker: async_sessionmaker[AsyncSession],
    store: FakeObjectStore,
    http_client: httpx.AsyncClient,
) -> FastAPI:
    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with sessionmaker() as session:
            yield session

    application.dependency_overrides[get_db_session] = _override_session
    application.dependency_overrides[get_object_store_dep] = lambda: store
    application.dependency_overrides[get_web_import_http_client_dep] = lambda: http_client
    return application


async def _login(client: AsyncClient, email: str, _tenant_id: uuid.UUID | None = None) -> str:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": _PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["access_token"])


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_api_discover_commit_repeat_sync_and_audit_trail(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    fake_store: FakeObjectStore,
    capture_ingestion_enqueues: list[tuple[uuid.UUID, uuid.UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_public_dns(monkeypatch)
    page_body = "<html><head><title>API Docs</title></head><body>Auth tokens v1.</body></html>"
    routes = {
        ("docs.example.com", "/"): _html_response(
            """<html><head><title>Home</title></head><body>
            <a href="/api">API Documentation</a>
            <a href="/spec.md">Markdown Spec</a>
            <a href="http://127.0.0.1/secret">SSRF loopback link</a>
            <a href="http://169.254.169.254/latest/meta-data/">SSRF IMDS link</a>
            <a href="http://10.0.0.1/internal">SSRF RFC1918 link</a>
            <a href="https://evil.outside.test/exfil">Cross-domain escape</a>
            </body></html>"""
        ),
        ("docs.example.com", "/api"): _html_response(page_body),
        ("docs.example.com", "/spec.md"): httpx.Response(
            200,
            text="# Spec\nBounded web import specification.",
            headers={"content-type": "text/markdown"},
        ),
    }

    async with httpx.AsyncClient(transport=_mock_transport(routes)) as mock_http:
        app = _make_app(sessionmaker, fake_store, mock_http)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            alice_token = await _login(api, seeded.alice_email, seeded.tenant_a)

            # Create Alice's Collection/Space
            col_resp = await api.post(
                "/api/v1/collections",
                json={"name": "Research Space", "description": "Web imports"},
                headers=_auth(alice_token),
            )
            assert col_resp.status_code == 201
            collection_id = col_resp.json()["id"]

            # 1. Discover preview
            disc = await api.post(
                "/api/v1/web-imports/discover",
                json={
                    "seed_urls": ["https://docs.example.com/"],
                    "goal": "API documentation and markdown spec",
                    "max_depth": 1,
                    "max_pages": 10,
                    "respect_robots_txt": False,
                },
                headers=_auth(alice_token),
            )
            assert disc.status_code == 200, disc.text
            disc_body = disc.json()
            discovered_urls = {i["final_url"] for i in disc_body["items"]}
            assert discovered_urls == {
                "https://docs.example.com/",
                "https://docs.example.com/api",
                "https://docs.example.com/spec.md",
            }
            # All 3 private/IMDS links skipped as ssrf_blocked, cross-domain as domain_not_allowed
            skipped_by_url = {s["url"]: s["reason"] for s in disc_body["skipped"]}
            assert skipped_by_url["http://127.0.0.1/secret"] == "ssrf_blocked"
            assert skipped_by_url["http://169.254.169.254/latest/meta-data/"] == "ssrf_blocked"
            assert skipped_by_url["http://10.0.0.1/internal"] == "ssrf_blocked"
            assert skipped_by_url["https://evil.outside.test/exfil"] == "domain_not_allowed"

            # 2. Commit selected subset (only /api and /spec.md)
            commit1 = await api.post(
                "/api/v1/web-imports/commit",
                json={
                    "collection_id": collection_id,
                    "urls": [
                        "https://docs.example.com/api",
                        "https://docs.example.com/spec.md",
                    ],
                    "goal": "API documentation",
                    "respect_robots_txt": False,
                },
                headers=_auth(alice_token),
            )
            assert commit1.status_code == 201, commit1.text
            c1 = commit1.json()
            assert len(c1["imported"]) == 2
            assert {i["status"] for i in c1["imported"]} == {"created"}
            assert len(capture_ingestion_enqueues) == 2
            api_doc_id = next(
                i["document_id"] for i in c1["imported"] if i["final_url"].endswith("/api")
            )

            # 3. Repeat commit with identical content -> unchanged, zero duplicate docs!
            commit2 = await api.post(
                "/api/v1/web-imports/commit",
                json={
                    "collection_id": collection_id,
                    "urls": ["https://docs.example.com/api"],
                    "respect_robots_txt": False,
                },
                headers=_auth(alice_token),
            )
            assert commit2.status_code == 201
            c2 = commit2.json()
            assert c2["imported"][0]["status"] == "unchanged"
            assert c2["imported"][0]["document_id"] == api_doc_id

            # 4. Repeat commit after remote content changes -> updates in-place (same document_id)!
            routes[("docs.example.com", "/api")] = _html_response(
                "<html><head><title>API Docs v2</title></head>"
                "<body>Auth tokens v2 updated!</body></html>"
            )
            commit3 = await api.post(
                "/api/v1/web-imports/commit",
                json={
                    "collection_id": collection_id,
                    "urls": ["https://docs.example.com/api"],
                    "respect_robots_txt": False,
                },
                headers=_auth(alice_token),
            )
            assert commit3.status_code == 201
            c3 = commit3.json()
            assert c3["imported"][0]["status"] == "updated"
            assert c3["imported"][0]["document_id"] == api_doc_id

    # Verify DB document count (no duplicates) & audit trail (INV-6)
    async with sessionmaker() as verify:
        docs = await DocumentRepository(verify, seeded.tenant_a).list_in_collection(
            uuid.UUID(collection_id)
        )
        assert len(docs) == 2
        api_doc = next(d for d in docs if str(d.id) == api_doc_id)
        assert api_doc.source_path == "https://docs.example.com/api"
        assert api_doc.acl_enforced is False
        assert (api_doc.discovery_metadata or {}).get("origin") == "web_import"

        events = await AuditEventRepository(verify, seeded.tenant_a).list_recent(limit=50)
        actions = [e.action for e in events]
        assert AuditAction.WEB_IMPORT_DISCOVERED.value in actions
        assert AuditAction.WEB_IMPORT_COMMITTED.value in actions
        assert AuditAction.DOCUMENT_UPLOADED.value in actions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocked_seed",
    [
        "http://127.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://[::1]/secret",
        "http://[::ffff:127.0.0.1]/secret",
        "file:///etc/passwd",
        "ftp://docs.example.com/file.txt",
    ],
)
async def test_ssrf_seed_urls_rejected_with_422(
    blocked_seed: str,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    fake_store: FakeObjectStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_public_dns(monkeypatch)
    log: list[tuple[str, str]] = []
    async with httpx.AsyncClient(transport=_mock_transport({}, request_log=log)) as mock_http:
        app = _make_app(sessionmaker, fake_store, mock_http)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            token = await _login(api, seeded.alice_email, seeded.tenant_a)
            resp = await api.post(
                "/api/v1/web-imports/discover",
                json={"seed_urls": [blocked_seed], "respect_robots_txt": False},
                headers=_auth(token),
            )
            assert resp.status_code == 422, resp.text
            assert resp.json()["code"] == "url_blocked"
    assert log == []  # never contacted the network!


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "redirect_target",
    [
        "http://127.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
    ],
)
async def test_ssrf_redirect_from_public_seed_rejected_with_422(
    redirect_target: str,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    fake_store: FakeObjectStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_public_dns(monkeypatch)
    log: list[tuple[str, str]] = []
    routes = {
        ("public.example.com", "/bounce"): _redirect_response(redirect_target),
    }
    async with httpx.AsyncClient(transport=_mock_transport(routes, request_log=log)) as mock_http:
        app = _make_app(sessionmaker, fake_store, mock_http)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            token = await _login(api, seeded.alice_email, seeded.tenant_a)
            resp = await api.post(
                "/api/v1/web-imports/discover",
                json={
                    "seed_urls": ["https://public.example.com/bounce"],
                    "respect_robots_txt": False,
                },
                headers=_auth(token),
            )
            assert resp.status_code == 422, resp.text
            assert resp.json()["code"] in {"url_blocked", "domain_not_allowed"}
            # Even if allowed_domains tried to permit it, SSRF guard MUST still reject!
            resp_open = await api.post(
                "/api/v1/web-imports/discover",
                json={
                    "seed_urls": ["https://public.example.com/bounce"],
                    "same_origin_only": False,
                    "respect_robots_txt": False,
                },
                headers=_auth(token),
            )
            assert resp_open.status_code == 422
    # Only the initial public bounce was requested — never the private redirect target!
    assert all(host == "public.example.com" for host, _ in log)


@pytest.mark.asyncio
async def test_ssrf_dns_resolution_to_private_ip_and_redirect_child_blocked(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    fake_store: FakeObjectStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # DNS maps evil-rebind.example.com -> 169.254.169.254 and internal.example.com -> 10.0.0.1
    _stub_public_dns(
        monkeypatch,
        overrides={
            "rebind.example.com": "169.254.169.254",
            "internal.example.com": "10.0.0.1",
        },
    )
    log: list[tuple[str, str]] = []
    routes = {
        ("docs.example.com", "/"): _html_response(
            """<html><body>
            <a href="https://docs.example.com/redirect-internal">Bounce to internal</a>
            <a href="https://rebind.example.com/meta">Rebind host</a>
            <a href="https://docs.example.com/ok">Safe Page</a>
            </body></html>"""
        ),
        ("docs.example.com", "/redirect-internal"): _redirect_response(
            "http://internal.example.com/secret"
        ),
        ("docs.example.com", "/ok"): _html_response(
            "<html><title>OK</title><body>Safe</body></html>"
        ),
    }

    async with httpx.AsyncClient(transport=_mock_transport(routes, request_log=log)) as mock_http:
        app = _make_app(sessionmaker, fake_store, mock_http)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            token = await _login(api, seeded.alice_email, seeded.tenant_a)

            # Seed DNS -> IMDS rejected with 422 url_blocked
            seed_resp = await api.post(
                "/api/v1/web-imports/discover",
                json={
                    "seed_urls": ["https://rebind.example.com/meta"],
                    "respect_robots_txt": False,
                },
                headers=_auth(token),
            )
            assert seed_resp.status_code == 422
            assert seed_resp.json()["code"] == "url_blocked"

            # Child link DNS -> IMDS and redirect -> RFC1918 blocked even if domains allowlisted!
            child_resp = await api.post(
                "/api/v1/web-imports/discover",
                json={
                    "seed_urls": ["https://docs.example.com/"],
                    "allowed_domains": ["rebind.example.com", "internal.example.com"],
                    "max_depth": 1,
                    "respect_robots_txt": False,
                },
                headers=_auth(token),
            )
            assert child_resp.status_code == 200
            body = child_resp.json()
            assert {i["final_url"] for i in body["items"]} == {
                "https://docs.example.com/",
                "https://docs.example.com/ok",
            }
            skipped = {s["url"]: s["reason"] for s in body["skipped"]}
            assert skipped["https://rebind.example.com/meta"] == "ssrf_blocked"
            assert skipped["https://docs.example.com/redirect-internal"] == "ssrf_blocked"

    assert all(host == "docs.example.com" for host, _ in log)


@pytest.mark.asyncio
async def test_explicit_allowed_domains_permits_listed_domain_and_blocks_others(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    fake_store: FakeObjectStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_public_dns(monkeypatch)
    routes = {
        ("docs.example.com", "/"): _html_response(
            """<html><body>
            <a href="https://files.partner.org/manual.pdf">Partner Manual</a>
            <a href="https://unlisted.other.org/page">Unlisted</a>
            </body></html>"""
        ),
        ("files.partner.org", "/manual.pdf"): httpx.Response(
            200,
            content=b"%PDF-1.4 partner manual",
            headers={"content-type": "application/pdf"},
        ),
        ("unlisted.other.org", "/page"): _html_response("<html><body>Nope</body></html>"),
    }
    async with httpx.AsyncClient(transport=_mock_transport(routes)) as mock_http:
        app = _make_app(sessionmaker, fake_store, mock_http)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            token = await _login(api, seeded.alice_email, seeded.tenant_a)
            resp = await api.post(
                "/api/v1/web-imports/discover",
                json={
                    "seed_urls": ["https://docs.example.com/"],
                    "allowed_domains": ["files.partner.org"],
                    "max_depth": 1,
                    "respect_robots_txt": False,
                },
                headers=_auth(token),
            )
            assert resp.status_code == 200
            body = resp.json()
            assert "https://files.partner.org/manual.pdf" in {i["final_url"] for i in body["items"]}
            assert any(
                s["url"] == "https://unlisted.other.org/page"
                and s["reason"] == "domain_not_allowed"
                for s in body["skipped"]
            )


@pytest.mark.asyncio
async def test_security_invariants_401_403_404_and_422(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: _Seeded,
    fake_store: FakeObjectStore,
    durable_audit_ledger: RecordingDurableAuditTransactions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_public_dns(monkeypatch)
    routes = {
        ("docs.example.com", "/"): _html_response(
            "<html><title>Doc</title><body>Hello</body></html>"
        ),
        ("docs.example.com", "/evil-redirect"): _redirect_response("http://127.0.0.1/admin"),
    }

    async with httpx.AsyncClient(transport=_mock_transport(routes)) as mock_http:
        app = _make_app(sessionmaker, fake_store, mock_http)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            # INV-4: missing & malformed bearer -> 401
            unauth_disc = await api.post(
                "/api/v1/web-imports/discover",
                json={"seed_urls": ["https://docs.example.com/"]},
            )
            assert unauth_disc.status_code == 401

            bad_token = await api.post(
                "/api/v1/web-imports/commit",
                json={
                    "collection_id": str(uuid.uuid4()),
                    "urls": ["https://docs.example.com/"],
                },
                headers={"Authorization": "Bearer not-a-valid-jwt"},
            )
            assert bad_token.status_code == 401

            # INV-5: security-only role -> 403 + durable permission.denied
            sec_token = await _login(api, seeded.sec_email, seeded.tenant_a)
            forbidden = await api.post(
                "/api/v1/web-imports/discover",
                json={"seed_urls": ["https://docs.example.com/"]},
                headers=_auth(sec_token),
            )
            assert forbidden.status_code == 403
            assert any(
                ev.action == AuditAction.PERMISSION_DENIED.value
                for ev in durable_audit_ledger.events
            )

            alice_token = await _login(api, seeded.alice_email, seeded.tenant_a)
            bob_token = await _login(api, seeded.bob_email, seeded.tenant_a)
            carol_token = await _login(api, seeded.carol_email, seeded.tenant_b)

            # Create Carol's collection in Tenant B and Bob's collection in Tenant A
            carol_col = (
                await api.post(
                    "/api/v1/collections",
                    json={"name": "Carol Secret Space"},
                    headers=_auth(carol_token),
                )
            ).json()["id"]
            bob_col = (
                await api.post(
                    "/api/v1/collections",
                    json={"name": "Bob Private Space"},
                    headers=_auth(bob_token),
                )
            ).json()["id"]
            alice_col = (
                await api.post(
                    "/api/v1/collections",
                    json={"name": "Alice Space"},
                    headers=_auth(alice_token),
                )
            ).json()["id"]

            # INV-1: Alice committing into Carol's foreign-tenant Space -> 404 (never 403!)
            denials_before = len(durable_audit_ledger.events)
            cross_tenant = await api.post(
                "/api/v1/web-imports/commit",
                json={
                    "collection_id": carol_col,
                    "urls": ["https://docs.example.com/"],
                    "respect_robots_txt": False,
                },
                headers=_auth(alice_token),
            )
            assert cross_tenant.status_code == 404
            assert len(durable_audit_ledger.events) == denials_before + 1
            assert (
                durable_audit_ledger.events[-1].metadata["attempted_action"] == "web_import.commit"
            )

            # INV-2: Alice committing into Bob's same-tenant Space -> 404 + durable denial
            other_owner = await api.post(
                "/api/v1/web-imports/commit",
                json={
                    "collection_id": bob_col,
                    "urls": ["https://docs.example.com/"],
                    "respect_robots_txt": False,
                },
                headers=_auth(alice_token),
            )
            assert other_owner.status_code == 404
            assert len(durable_audit_ledger.events) == denials_before + 2

            # INV-8: malformed inputs & over-ceiling bounds -> 422
            for bad_payload in (
                {"seed_urls": []},
                {"seed_urls": ["https://docs.example.com/"], "max_depth": 99},
                {"seed_urls": ["https://docs.example.com/"], "max_pages": 9999},
                {
                    "seed_urls": ["https://docs.example.com/"],
                    "max_bytes_per_page": 10_000,
                    "max_total_bytes": 5_000,
                },
                {"seed_urls": ["https://docs.example.com/"], "allowed_domains": ["https://bad"]},
                {"seed_urls": ["https://docs.example.com/"], "allowed_file_types": ["exe"]},
                {"seed_urls": ["https://docs.example.com/"], "unexpected_field": True},
            ):
                bad_resp = await api.post(
                    "/api/v1/web-imports/discover",
                    json=bad_payload,
                    headers=_auth(alice_token),
                )
                assert bad_resp.status_code == 422, (bad_payload, bad_resp.text)

            # Commit with SSRF URL -> 422 url_blocked
            ssrf_commit = await api.post(
                "/api/v1/web-imports/commit",
                json={
                    "collection_id": alice_col,
                    "urls": ["http://169.254.169.254/latest/meta-data/"],
                    "respect_robots_txt": False,
                },
                headers=_auth(alice_token),
            )
            assert ssrf_commit.status_code == 422
            assert ssrf_commit.json()["code"] == "url_blocked"

            # Commit with redirect to loopback -> 422 url_blocked
            redirect_commit = await api.post(
                "/api/v1/web-imports/commit",
                json={
                    "collection_id": alice_col,
                    "urls": ["https://docs.example.com/evil-redirect"],
                    "same_origin_only": False,
                    "respect_robots_txt": False,
                },
                headers=_auth(alice_token),
            )
            assert redirect_commit.status_code == 422
            assert redirect_commit.json()["code"] == "url_blocked"

            # Commit with URL outside declared seed origin -> 422 domain_not_allowed
            escape_commit = await api.post(
                "/api/v1/web-imports/commit",
                json={
                    "collection_id": alice_col,
                    "seed_urls": ["https://docs.example.com/"],
                    "urls": ["https://evil.outside.test/leak"],
                    "respect_robots_txt": False,
                },
                headers=_auth(alice_token),
            )
            assert escape_commit.status_code == 422
            assert escape_commit.json()["code"] == "domain_not_allowed"

            # Verify zero documents were written into Carol's Space
            async with sessionmaker() as verify:
                carol_docs = await DocumentRepository(verify, seeded.tenant_b).list_in_collection(
                    uuid.UUID(carol_col)
                )
                assert carol_docs == []
                alice_docs = await DocumentRepository(verify, seeded.tenant_a).list_in_collection(
                    uuid.UUID(alice_col)
                )
                assert alice_docs == []
                # Sanity: CollectionRepository still clean
                assert (
                    await CollectionRepository(verify, seeded.tenant_b).get(uuid.UUID(carol_col))
                    is not None
                )
