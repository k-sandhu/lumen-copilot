"""Bounded, goal-directed web import orchestration service (spec 0054, #958).

Composes the crawler, SSRF-hardened fetcher, tenant/owner-scoped Collection and
Document repositories, object store, ingestion enqueue seam, and canonical
product audit sink + durable denial recorder:

* ``discover`` — validates bounds against deployment ceilings, runs bounded
  goal-directed (or deterministic) discovery, and emits
  ``web_import.discovered`` (INV-6);
* ``commit`` — verifies caller ownership of the target Space/Collection within
  the token-bound tenant (returning ``None`` -> 404 + durable
  ``permission.denied`` on foreign-tenant / non-owned / missing collection,
  INV-1/INV-2), re-fetches every selected URL through the SSRF guard,
  deduplicates repeat imports by canonical ``source_path`` (updating in-place
  or skipping unchanged without creating duplicate documents), stores bytes in
  ``ObjectStore``, enqueues ingestion after commit, and emits
  ``web_import.committed`` (+ ``document.uploaded`` for new rows, INV-6).
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Sequence
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import httpx
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from app.connectors.web.fetch import UrlBlockedError, validate_url_syntactic
from app.core.config import Settings
from app.core.errors import ValidationError
from app.core.logging import get_logger
from app.db.repositories import CollectionRepository, DocumentRepository
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AuditOutcome, DocumentStatus
from app.domain.web_import import (
    WEB_IMPORT_DEFAULT_MAX_BYTES_PER_PAGE,
    WEB_IMPORT_DEFAULT_MAX_DEPTH,
    WEB_IMPORT_DEFAULT_MAX_PAGES,
    WEB_IMPORT_DEFAULT_MAX_TOTAL_BYTES,
    WEB_IMPORT_MAX_REDIRECTS,
    WEB_IMPORT_MAX_SEEDS,
    CommittedWebItem,
    FailedWebUrl,
    WebImportBounds,
    WebImportCommitResult,
    WebImportDiscoveryResult,
    canonicalize_url,
    extract_html_document,
    is_url_in_scope,
    normalize_domain,
    normalize_file_types,
    url_origin,
)
from app.ingestion.contract import require_embedding_work_admission
from app.services.audit import AuditSink, PermissionDeniedContext, audited_resource
from app.services.sources_service import _dispatch_off_loop
from app.services.web_import.crawler import BoundedWebCrawler, RobotsPolicyCache
from app.services.web_import.fetcher import (
    ContentTypeNotAllowedError,
    DomainBlockedError,
    FetchedResource,
    PageSizeExceededError,
    TotalBudgetExceededError,
    WebImportFetchError,
    fetch_bounded_resource,
)
from app.storage import ObjectStore

log = get_logger(__name__)

_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_import_filename(title: str, url: str, *, file_type: str) -> str:
    """Derive a clean, extension-matched filename for a committed web item."""
    ext = {
        "html": "txt",
        "xml": "txt",
        "txt": "txt",
        "md": "md",
        "pdf": "pdf",
        "docx": "docx",
    }.get(file_type, "txt")
    candidate = title.strip() or urlsplit(url).path.rsplit("/", 1)[-1] or "web-page"
    # Strip existing matching extension to avoid ".pdf.pdf".
    if candidate.lower().endswith(f".{ext}"):
        candidate = candidate[: -(len(ext) + 1)]
    slug = _SLUG_RE.sub("_", candidate).strip("._")[:120] or "web-page"
    return f"{slug}.{ext}"


def _public_audit_url(url: str) -> str:
    """Strip userinfo, query parameters, and fragments before audit recording."""
    parts = urlsplit(url)
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def _storage_payload_and_mime(fetched: FetchedResource) -> tuple[bytes, str, str]:
    """Convert a fetched resource to ``(payload_bytes, storage_mime, title)``."""
    if fetched.file_type == "html" and fetched.text is not None:
        parsed = extract_html_document(fetched.text, base_url=fetched.final_url)
        text = parsed.text or parsed.title or fetched.final_url
        title = parsed.title or _fallback_title(fetched.final_url)
        return text.encode("utf-8"), "text/plain", title

    if fetched.file_type == "xml" and fetched.text is not None:
        text = fetched.text.strip() or fetched.final_url
        return text.encode("utf-8"), "text/plain", _fallback_title(fetched.final_url)

    if fetched.file_type == "md" and fetched.text is not None:
        text = fetched.text.strip() or fetched.final_url
        first_line = next(
            (ln.strip().lstrip("# ").strip() for ln in text.splitlines() if ln.strip()),
            "",
        )
        return (
            text.encode("utf-8"),
            "text/markdown",
            first_line[:200] or _fallback_title(fetched.final_url),
        )

    if fetched.file_type == "txt" and fetched.text is not None:
        text = fetched.text.strip() or fetched.final_url
        first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        return (
            text.encode("utf-8"),
            "text/plain",
            first_line[:200] or _fallback_title(fetched.final_url),
        )

    if fetched.file_type == "pdf":
        return fetched.body, "application/pdf", _fallback_title(fetched.final_url)

    if fetched.file_type == "docx":
        return (
            fetched.body,
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            _fallback_title(fetched.final_url),
        )

    return fetched.body, "text/plain", _fallback_title(fetched.final_url)


def _fallback_title(url: str) -> str:
    path = urlsplit(url).path.rstrip("/")
    if path:
        seg = path.rsplit("/", 1)[-1]
        if seg:
            return seg
    return urlsplit(url).hostname or url


class WebImportService:
    """Bounded, goal-directed web discovery and Collection commit service."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        owner_id: UUID,
        object_store: ObjectStore,
        audit: AuditSink,
        denials: PermissionDeniedContext,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._session = session
        self._tenant_id = tenant_id
        self._owner_id = owner_id
        self._collections = CollectionRepository(session, tenant_id)
        self._documents = DocumentRepository(session, tenant_id)
        self._object_store = object_store
        self._audit = audit
        denials.assert_user(tenant_id, owner_id)
        self._denials = denials
        self._request_id = denials.request_id
        self._source_ip = denials.source_ip
        self._settings = settings
        self._http_client = http_client

    # --- Bounds & domain validation (INV-8) ---------------------------------

    def _build_bounds(
        self,
        *,
        max_depth: int | None,
        max_pages: int | None,
        max_bytes_per_page: int | None,
        max_total_bytes: int | None,
        same_origin_only: bool,
        allowed_domains: Sequence[str],
        allowed_file_types: Sequence[str] | None,
        respect_robots_txt: bool,
    ) -> WebImportBounds:
        depth = WEB_IMPORT_DEFAULT_MAX_DEPTH if max_depth is None else max_depth
        pages = WEB_IMPORT_DEFAULT_MAX_PAGES if max_pages is None else max_pages
        per_page = (
            min(WEB_IMPORT_DEFAULT_MAX_BYTES_PER_PAGE, self._settings.web_import_max_bytes_per_page)
            if max_bytes_per_page is None
            else max_bytes_per_page
        )
        total = (
            min(WEB_IMPORT_DEFAULT_MAX_TOTAL_BYTES, self._settings.web_import_max_total_bytes)
            if max_total_bytes is None
            else max_total_bytes
        )

        if depth < 0 or depth > self._settings.web_import_max_depth:
            raise ValidationError(
                f"max_depth must be between 0 and {self._settings.web_import_max_depth}",
                code="invalid_bounds",
            )
        if pages < 1 or pages > self._settings.web_import_max_pages:
            raise ValidationError(
                f"max_pages must be between 1 and {self._settings.web_import_max_pages}",
                code="invalid_bounds",
            )
        if per_page < 1024 or per_page > self._settings.web_import_max_bytes_per_page:
            raise ValidationError(
                "max_bytes_per_page must be between 1024 and "
                f"{self._settings.web_import_max_bytes_per_page}",
                code="invalid_bounds",
            )
        if total < 1024 or total > self._settings.web_import_max_total_bytes:
            raise ValidationError(
                "max_total_bytes must be between 1024 and "
                f"{self._settings.web_import_max_total_bytes}",
                code="invalid_bounds",
            )
        if total < per_page:
            raise ValidationError(
                "max_total_bytes must be greater than or equal to max_bytes_per_page",
                code="invalid_bounds",
            )

        try:
            normalized_domains = frozenset(normalize_domain(d) for d in allowed_domains)
        except ValueError as exc:
            raise ValidationError(str(exc), code="invalid_domain") from exc

        try:
            normalized_types = normalize_file_types(
                list(allowed_file_types) if allowed_file_types is not None else None
            )
        except ValueError as exc:
            raise ValidationError(str(exc), code="invalid_file_type") from exc

        return WebImportBounds(
            max_depth=depth,
            max_pages=pages,
            max_bytes_per_page=per_page,
            max_total_bytes=total,
            same_origin_only=same_origin_only,
            allowed_domains=normalized_domains,
            allowed_file_types=normalized_types,
            respect_robots_txt=respect_robots_txt,
            max_redirects=WEB_IMPORT_MAX_REDIRECTS,
            timeout_seconds=self._settings.web_import_timeout_seconds,
        )

    # --- Use cases ----------------------------------------------------------

    async def discover(
        self,
        *,
        seed_urls: Sequence[str],
        goal: str | None = None,
        max_depth: int | None = None,
        max_pages: int | None = None,
        max_bytes_per_page: int | None = None,
        max_total_bytes: int | None = None,
        same_origin_only: bool = True,
        allowed_domains: Sequence[str] = (),
        allowed_file_types: Sequence[str] | None = None,
        respect_robots_txt: bool = True,
        cancel_event: asyncio.Event | None = None,
    ) -> WebImportDiscoveryResult:
        """Preview linked pages & files discovered from ``seed_urls`` within bounds."""
        if not seed_urls or len(seed_urls) > WEB_IMPORT_MAX_SEEDS:
            raise ValidationError(
                f"seed_urls must contain between 1 and {WEB_IMPORT_MAX_SEEDS} URLs",
                code="invalid_seed_urls",
            )

        bounds = self._build_bounds(
            max_depth=max_depth,
            max_pages=max_pages,
            max_bytes_per_page=max_bytes_per_page,
            max_total_bytes=max_total_bytes,
            same_origin_only=same_origin_only,
            allowed_domains=allowed_domains,
            allowed_file_types=allowed_file_types,
            respect_robots_txt=respect_robots_txt,
        )

        crawler = BoundedWebCrawler(
            user_agent=self._settings.web_user_agent,
            http_client=self._http_client,
        )
        result = await crawler.discover(
            seed_urls=seed_urls,
            goal=goal,
            bounds=bounds,
            cancel_event=cancel_event,
        )

        await self._audit.emit(
            action=AuditAction.WEB_IMPORT_DISCOVERED,
            actor=AuditActor.user(self._owner_id),
            resource_type="web_import",
            resource_id=self._request_id,
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "mode": result.stats.mode,
                "seed_count": result.stats.seed_count,
                "seed_urls": [_public_audit_url(u) for u in seed_urls],
                "fetched_pages": result.stats.fetched_pages,
                "discovered_items": result.stats.discovered_items,
                "skipped_count": result.stats.skipped_count,
                "failed_count": result.stats.failed_count,
                "total_bytes_fetched": result.stats.total_bytes_fetched,
                "budget_exhausted": result.stats.budget_exhausted,
                "cancelled": result.stats.cancelled,
            },
        )
        return result

    @audited_resource("web_import.commit", "collection", "collection_id", missing_result=True)
    async def commit(
        self,
        *,
        collection_id: UUID,
        urls: Sequence[str],
        goal: str | None = None,
        seed_urls: Sequence[str] = (),
        same_origin_only: bool = True,
        allowed_domains: Sequence[str] = (),
        max_bytes_per_page: int | None = None,
        max_total_bytes: int | None = None,
        allowed_file_types: Sequence[str] | None = None,
        respect_robots_txt: bool = True,
    ) -> WebImportCommitResult | None:
        """Fetch selected URLs through the SSRF guard and commit into ``collection_id``.

        Returns ``None`` (mapped to 404 by the router, with durable
        ``permission.denied`` audit) when ``collection_id`` does not exist in
        the caller's tenant or is owned by another user (INV-1/INV-2).
        """
        collection = await self._collections.get(collection_id)
        if collection is None or collection.owner_id != self._owner_id:
            await self._denials.emit(
                resource_type="collection",
                resource_id=str(collection_id),
                attempted_action="web_import.commit",
                reason="not_visible",
            )
            return None

        if not urls or len(urls) > self._settings.web_import_max_pages:
            raise ValidationError(
                f"urls must contain between 1 and {self._settings.web_import_max_pages} URLs",
                code="invalid_urls",
            )

        bounds = self._build_bounds(
            max_depth=0,
            max_pages=min(len(urls), self._settings.web_import_max_pages),
            max_bytes_per_page=max_bytes_per_page,
            max_total_bytes=max_total_bytes,
            same_origin_only=same_origin_only,
            allowed_domains=allowed_domains,
            allowed_file_types=allowed_file_types,
            respect_robots_txt=respect_robots_txt,
        )

        # Validate every requested URL syntactically (SSRF fail-closed -> 422).
        deduped_urls: list[tuple[str, str]] = []
        seen_requested: set[str] = set()
        skipped_duplicates = 0

        for raw in urls:
            stripped = raw.strip()
            try:
                validate_url_syntactic(stripped)
            except UrlBlockedError as exc:
                raise ValidationError(exc.detail, code=exc.code) from exc
            canonical = canonicalize_url(stripped)
            if canonical in seen_requested:
                skipped_duplicates += 1
                continue
            seen_requested.add(canonical)
            deduped_urls.append((stripped, canonical))

        # Build domain scope from explicit seed_urls (if given) or the requested URLs.
        scope_seeds = list(seed_urls) if seed_urls else [u for u, _ in deduped_urls]
        seed_origins_set: set[tuple[str, str, int]] = set()
        seed_hosts_set: set[str] = set()
        for raw_seed in scope_seeds:
            try:
                host = validate_url_syntactic(raw_seed.strip())
            except UrlBlockedError as exc:
                raise ValidationError(exc.detail, code=exc.code) from exc
            canonical_seed = canonicalize_url(raw_seed.strip())
            seed_origins_set.add(url_origin(canonical_seed))
            seed_hosts_set.add(host.lower())

        seed_origins = frozenset(seed_origins_set)
        seed_hosts = frozenset(seed_hosts_set)

        def _in_scope(candidate: str) -> bool:
            return is_url_in_scope(
                candidate,
                seed_origins=seed_origins,
                seed_hosts=seed_hosts,
                allowed_domains=bounds.allowed_domains,
                same_origin_only=bounds.same_origin_only,
            )

        # If explicit seed_urls or allowed_domains were provided, enforce scope on
        # every selected URL before fetching anything.
        if seed_urls or bounds.allowed_domains:
            for raw_u, canonical_u in deduped_urls:
                if not _in_scope(canonical_u):
                    raise ValidationError(
                        f"URL {raw_u!r} is outside allowed origin/domain scope",
                        code="domain_not_allowed",
                    )

        require_embedding_work_admission(self._settings.embedding_space_fingerprint)

        # Index existing documents in this collection by canonical source_path
        # so repeat imports update in-place / skip unchanged without duplicates.
        existing_docs = await self._documents.list_in_collection(collection_id)
        existing_by_source_path = {
            canonicalize_url(doc.source_path): doc
            for doc in existing_docs
            if doc.source_path and doc.source_path.startswith(("http://", "https://"))
        }

        imported: list[CommittedWebItem] = []
        failed: list[FailedWebUrl] = []
        total_bytes_imported = 0
        seen_final: set[str] = set()
        docs_to_ingest: list[UUID] = []

        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(
            timeout=bounds.timeout_seconds,
            follow_redirects=False,
        )
        robots = (
            RobotsPolicyCache(
                client=client,
                user_agent=self._settings.web_user_agent,
                timeout_seconds=bounds.timeout_seconds,
                max_redirects=bounds.max_redirects,
            )
            if bounds.respect_robots_txt
            else None
        )

        try:
            for raw_url, _canonical in deduped_urls:
                remaining_bytes = bounds.max_total_bytes - total_bytes_imported
                if remaining_bytes <= 0:
                    failed.append(
                        FailedWebUrl(
                            url=raw_url,
                            code="byte_budget_exceeded",
                            detail=f"max_total_bytes budget ({bounds.max_total_bytes}) exhausted",
                            depth=0,
                            discovered_from=None,
                        )
                    )
                    continue

                if robots is not None:
                    allowed, robots_reason = await robots.is_allowed(raw_url)
                    if not allowed:
                        if robots_reason == "ssrf_blocked":
                            raise ValidationError(
                                f"URL {raw_url!r} failed SSRF guard",
                                code="url_blocked",
                            )
                        failed.append(
                            FailedWebUrl(
                                url=raw_url,
                                code="robots_disallowed",
                                detail="disallowed by robots.txt",
                                depth=0,
                                discovered_from=None,
                            )
                        )
                        continue

                try:
                    fetched = await fetch_bounded_resource(
                        raw_url,
                        client=client,
                        user_agent=self._settings.web_user_agent,
                        timeout_seconds=bounds.timeout_seconds,
                        max_bytes_per_page=bounds.max_bytes_per_page,
                        remaining_total_bytes=remaining_bytes,
                        max_redirects=bounds.max_redirects,
                        allowed_file_types=bounds.allowed_file_types,
                        domain_check=_in_scope,
                    )
                except UrlBlockedError as exc:
                    # SSRF violation during commit (e.g. DNS rebind or redirect to
                    # private IP) fails closed with 422 url_blocked.
                    raise ValidationError(exc.detail, code=exc.code) from exc
                except DomainBlockedError as exc:
                    raise ValidationError(exc.detail, code=exc.code) from exc
                except (
                    ContentTypeNotAllowedError,
                    PageSizeExceededError,
                    TotalBudgetExceededError,
                    WebImportFetchError,
                ) as exc:
                    failed.append(
                        FailedWebUrl(
                            url=raw_url,
                            code=exc.code,
                            detail=exc.detail,
                            depth=0,
                            discovered_from=None,
                        )
                    )
                    continue

                canonical_final = canonicalize_url(fetched.final_url)
                if canonical_final in seen_final:
                    skipped_duplicates += 1
                    continue
                seen_final.add(canonical_final)

                payload, storage_mime, title = _storage_payload_and_mime(fetched)
                if not payload:
                    failed.append(
                        FailedWebUrl(
                            url=raw_url,
                            code="empty_content",
                            detail="fetched resource contained no importable content",
                            depth=0,
                            discovered_from=None,
                        )
                    )
                    continue

                content_sha256 = hashlib.sha256(payload).hexdigest()
                filename = _safe_import_filename(
                    title, canonical_final, file_type=fetched.file_type
                )
                provenance: dict[str, object] = {
                    "origin": "web_import",
                    "source_url": canonical_final,
                    "original_content_type": fetched.content_type,
                    "file_type": fetched.file_type,
                    "content_sha256": content_sha256,
                }
                if goal and goal.strip():
                    provenance["goal"] = goal.strip()[:500]
                if fetched.redirect_chain:
                    provenance["redirect_count"] = len(fetched.redirect_chain)

                existing = existing_by_source_path.get(canonical_final)
                if existing is not None:
                    prev_meta = existing.discovery_metadata or {}
                    if prev_meta.get("content_sha256") == content_sha256:
                        imported.append(
                            CommittedWebItem(
                                url=raw_url,
                                final_url=canonical_final,
                                document_id=existing.id,
                                filename=existing.filename,
                                title=existing.title or title[:512],
                                content_type=existing.mime_type,
                                size_bytes=existing.size_bytes,
                                status="unchanged",
                                content_sha256=content_sha256,
                            )
                        )
                        continue

                    stored = await self._object_store.put(
                        tenant_id=str(self._tenant_id),
                        data=payload,
                        content_type=storage_mime,
                        filename=filename,
                    )
                    updated = await self._documents.update_from_sync(
                        existing.id,
                        filename=filename,
                        mime_type=storage_mime,
                        size_bytes=stored.size_bytes,
                        storage_key=stored.key,
                        status=DocumentStatus.PENDING,
                        acl_principals=None,
                        acl_synced_at=None,
                        acl_scope_ids=None,
                        title=title[:512],
                        source_path=canonical_final,
                        discovery_metadata=provenance,
                    )
                    doc_id = updated.id if updated is not None else existing.id
                    total_bytes_imported += stored.size_bytes
                    docs_to_ingest.append(doc_id)
                    imported.append(
                        CommittedWebItem(
                            url=raw_url,
                            final_url=canonical_final,
                            document_id=doc_id,
                            filename=filename,
                            title=title[:512],
                            content_type=storage_mime,
                            size_bytes=stored.size_bytes,
                            status="updated",
                            content_sha256=content_sha256,
                        )
                    )
                    continue

                stored = await self._object_store.put(
                    tenant_id=str(self._tenant_id),
                    data=payload,
                    content_type=storage_mime,
                    filename=filename,
                )
                created = await self._documents.create(
                    owner_id=self._owner_id,
                    collection_id=collection_id,
                    filename=filename,
                    mime_type=storage_mime,
                    size_bytes=stored.size_bytes,
                    storage_key=stored.key,
                    acl_enforced=False,
                    status=DocumentStatus.PENDING,
                    title=title[:512],
                    source_path=canonical_final,
                    discovery_metadata=provenance,
                )
                existing_by_source_path[canonical_final] = created
                total_bytes_imported += stored.size_bytes
                docs_to_ingest.append(created.id)
                await self._audit.emit(
                    action=AuditAction.DOCUMENT_UPLOADED,
                    actor=AuditActor.user(self._owner_id),
                    resource_type="document",
                    resource_id=str(created.id),
                    outcome=AuditOutcome.ALLOWED,
                    request_id=self._request_id,
                    source_ip=self._source_ip,
                    metadata={
                        "collection_id": str(collection_id),
                        "filename": filename,
                        "origin": "web_import",
                        "source_url": _public_audit_url(canonical_final),
                    },
                )
                imported.append(
                    CommittedWebItem(
                        url=raw_url,
                        final_url=canonical_final,
                        document_id=created.id,
                        filename=filename,
                        title=title[:512],
                        content_type=storage_mime,
                        size_bytes=stored.size_bytes,
                        status="created",
                        content_sha256=content_sha256,
                    )
                )
        finally:
            if owns_client:
                await client.aclose()

        created_count = sum(1 for item in imported if item.status == "created")
        updated_count = sum(1 for item in imported if item.status == "updated")
        unchanged_count = sum(1 for item in imported if item.status == "unchanged")

        await self._audit.emit(
            action=AuditAction.WEB_IMPORT_COMMITTED,
            actor=AuditActor.user(self._owner_id),
            resource_type="collection",
            resource_id=str(collection_id),
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={
                "collection_id": str(collection_id),
                "created_count": created_count,
                "updated_count": updated_count,
                "unchanged_count": unchanged_count,
                "failed_count": len(failed),
                "skipped_duplicates": skipped_duplicates,
                "total_bytes_imported": total_bytes_imported,
                "document_ids": [str(item.document_id) for item in imported],
                "source_urls": [_public_audit_url(item.final_url) for item in imported],
            },
        )

        for doc_id in docs_to_ingest:
            self._enqueue_ingestion_after_commit(doc_id)

        return WebImportCommitResult(
            collection_id=collection_id,
            imported=tuple(imported),
            failed=tuple(failed),
            skipped_duplicates=skipped_duplicates,
            total_bytes_imported=total_bytes_imported,
        )

    def _enqueue_ingestion_after_commit(self, document_id: UUID) -> None:
        """Schedule ingestion via the single tasks enqueue point after commit."""
        import app.tasks as tasks

        tenant_id = self._tenant_id

        def _enqueue() -> None:
            tasks.enqueue_ingestion(tenant_id, document_id)

        def _on_commit(_session: object) -> None:
            _dispatch_off_loop(
                _enqueue,
                name="enqueue-web-import-ingestion",
            )

        event.listen(self._session.sync_session, "after_commit", _on_commit, once=True)


__all__ = ["WebImportService"]
