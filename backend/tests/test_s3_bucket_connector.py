"""Offline tests for the Cloud Object Storage (s3_bucket) connector (Issue #1161).

Covers:
* Config validation & normalization across AWS S3, GCS S3-interop, Cloudflare R2,
  MinIO, and Azure Blob SAS/HTTP endpoints (INV-8);
* SSRF egress guard enforcement at config time (DNS-free IP literal check) and
  at fetch time (off-loop DNS resolution, IP pinning, redirect refusal);
* Full prefix sync across multiple prefixes, S3 pagination, Azure Blob XML
  listing + inline metadata/tags, text/Markdown/HTML/PDF/DOCX/PPTX/XLSX parsing;
* Oversized object skip (declared Content-Length AND streamed byte cap) and
  unsupported extension skip with accurate ``skipped_count``;
* ETag + LastModified incremental change detection (0 GetObject calls for
  unchanged objects), modified object re-fetch, and deleted-key reconciliation;
* Cursor expiry (HTTP 410, corrupted JSON, version/bucket/prefix mismatch) vs
  transient provider faults (HTTP 500, network errors -> typed ConnectorError);
* Prefix policy manifest (``.lumen-acl.json``) cascade invalidation:
  ``stale_scope_ids``, healthy descendant re-examination, and fail-closed
  ``PageIntegrity.INCOMPLETE`` on enumeration failure, budget exhaustion, or
  malformed/unreadable policy/tags;
* Pure ACL mapping & INV-1/INV-2 isolation negative tests (fail closed on
  missing payload, unattested email, group/domain/IAM role, revoked/expired/
  metadata-only entries, direct-only inheritance reduction, object allow-list
  narrowing);
* Health probe & SDK conformance verification.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import unquote

import httpx
import pytest

import app.net.egress as net_egress
from app.connectors.base import (
    AclMappingContext,
    ConnectorConfigError,
    ConnectorError,
    ConnectorRun,
    CursorExpiredError,
    FullSyncResult,
    PageIntegrity,
    SyncPage,
    get_fetch_changes,
    get_map_acl,
    get_oauth_spec,
)
from app.connectors.registry import get_connector, registered_types
from app.connectors.s3_bucket import CONNECTOR, S3BucketConnector
from app.connectors.s3_bucket.acl import (
    extract_object_acl_inputs,
    map_acl,
    parse_policy_manifest,
)
from app.connectors.s3_bucket.connector import _CASCADE_REFETCH_BUDGET, extract_html_text
from app.domain.entities import Source, SourceStatus
from tests.conformance import kit
from tests.conformance.prohibitions import (
    check_execution_context_prohibitions,
    connector_package_path,
)

ALICE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
BOB_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
CHARLIE_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")

DEFAULT_CTX = AclMappingContext(
    email_to_user_id={
        "alice@acme.test": ALICE_ID,
        "bob@acme.test": BOB_ID,
    },
    evaluated_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
)


@dataclass
class FakeObject:
    key: str
    body: bytes
    etag: str = "etag-1"
    last_modified: str = "2026-07-18T10:00:00Z"
    content_type: str = "text/plain"
    metadata: dict[str, str] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)
    declared_size: int | None = None
    declared_content_length: int | None = None


class FakeS3Server:
    """In-memory S3-compatible + Azure Blob REST double for hermetic tests."""

    def __init__(self, *, provider: str = "s3", bucket: str = "acme-docs") -> None:
        self.provider = provider
        self.bucket = bucket
        self.objects: dict[str, FakeObject] = {}
        self.page_size: int = 1000
        self.fail_all: bool = False
        self.fail_prefix_listings: set[str] = set()
        self.fail_get_keys: set[str] = set()
        self.fail_tag_keys: set[str] = set()
        self.redirect_keys: dict[str, str] = {}
        self.rate_limit_once_keys: set[str] = set()
        self.expired_tokens: set[str] = set()
        self.fault_tokens: set[str] = set()
        self.requests: list[httpx.Request] = []
        self.get_keys: list[str] = []

    def put(
        self,
        key: str,
        body: bytes,
        *,
        etag: str = "etag-1",
        last_modified: str = "2026-07-18T10:00:00Z",
        content_type: str = "text/plain",
        metadata: dict[str, str] | None = None,
        tags: dict[str, str] | None = None,
        declared_size: int | None = None,
        declared_content_length: int | None = None,
    ) -> FakeObject:
        obj = FakeObject(
            key=key,
            body=body,
            etag=etag,
            last_modified=last_modified,
            content_type=content_type,
            metadata=dict(metadata or {}),
            tags=dict(tags or {}),
            declared_size=declared_size,
            declared_content_length=declared_content_length,
        )
        self.objects[key] = obj
        return obj

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_all:
            return httpx.Response(500, text="internal object storage error")

        params = request.url.params
        if self.provider == "azure_blob" and params.get("comp") == "list":
            return self._handle_azure_list(params)
        if params.get("list-type") == "2":
            return self._handle_s3_list(params)

        key = self._extract_key(request.url.path)
        if key in self.redirect_keys:
            return httpx.Response(302, headers={"Location": self.redirect_keys[key]})

        if "tagging" in params or params.get("comp") == "tags":
            return self._handle_tags(key)

        return self._handle_get(key)

    def _extract_key(self, raw_path: str) -> str:
        trimmed = raw_path.lstrip("/")
        prefix = f"{self.bucket}/"
        if trimmed.startswith(prefix):
            trimmed = trimmed[len(prefix) :]
        return unquote(trimmed)

    def _handle_s3_list(self, params: httpx.QueryParams) -> httpx.Response:
        token = params.get("continuation-token", "")
        prefix = params.get("prefix", "")
        if token in self.expired_tokens:
            return httpx.Response(410, text="ExpiredToken")
        if token in self.fault_tokens:
            return httpx.Response(500, text="TransientListFailure")
        if prefix in self.fail_prefix_listings:
            return httpx.Response(500, text="PrefixEnumerationFailed")

        max_keys = min(int(params.get("max-keys", "1000")), self.page_size)
        matching = [
            obj for key, obj in sorted(self.objects.items()) if not prefix or key.startswith(prefix)
        ]
        offset = int(token.removeprefix("offset:")) if token.startswith("offset:") else 0
        batch = matching[offset : offset + max_keys]
        has_more = offset + len(batch) < len(matching)
        next_tok = f"offset:{offset + len(batch)}" if has_more else ""

        items_xml = "".join(
            "<Contents>"
            f"<Key>{obj.key}</Key>"
            f"<LastModified>{obj.last_modified}</LastModified>"
            f'<ETag>"{obj.etag}"</ETag>'
            f"<Size>{obj.declared_size if obj.declared_size is not None else len(obj.body)}</Size>"
            "</Contents>"
            for obj in batch
        )
        next_xml = f"<NextContinuationToken>{next_tok}</NextContinuationToken>" if has_more else ""
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<Name>{self.bucket}</Name>"
            f"<Prefix>{prefix}</Prefix>"
            f"<IsTruncated>{'true' if has_more else 'false'}</IsTruncated>"
            f"{next_xml}"
            f"{items_xml}"
            "</ListBucketResult>"
        )
        return httpx.Response(200, text=xml, headers={"Content-Type": "application/xml"})

    def _handle_azure_list(self, params: httpx.QueryParams) -> httpx.Response:
        marker = params.get("marker", "")
        prefix = params.get("prefix", "")
        if marker in self.expired_tokens:
            return httpx.Response(410, text="ExpiredMarker")
        if marker in self.fault_tokens:
            return httpx.Response(500, text="TransientAzureListFailure")
        if prefix in self.fail_prefix_listings:
            return httpx.Response(500, text="AzurePrefixEnumFailed")

        max_results = min(int(params.get("maxresults", "1000")), self.page_size)
        matching = [
            obj for key, obj in sorted(self.objects.items()) if not prefix or key.startswith(prefix)
        ]
        offset = int(marker.removeprefix("offset:")) if marker.startswith("offset:") else 0
        batch = matching[offset : offset + max_results]
        has_more = offset + len(batch) < len(matching)
        next_marker = f"offset:{offset + len(batch)}" if has_more else ""

        blobs_xml = []
        for obj in batch:
            size = obj.declared_size if obj.declared_size is not None else len(obj.body)
            meta_xml = "".join(f"<{k}>{v}</{k}>" for k, v in obj.metadata.items())
            tags_xml = "".join(
                f"<Tag><Key>{k}</Key><Value>{v}</Value></Tag>" for k, v in obj.tags.items()
            )
            blobs_xml.append(
                "<Blob>"
                f"<Name>{obj.key}</Name>"
                "<Properties>"
                f"<Last-Modified>{obj.last_modified}</Last-Modified>"
                f'<Etag>"{obj.etag}"</Etag>'
                f"<Content-Length>{size}</Content-Length>"
                f"<Content-Type>{obj.content_type}</Content-Type>"
                "</Properties>"
                f"<Metadata>{meta_xml}</Metadata>"
                f"<Tags><TagSet>{tags_xml}</TagSet></Tags>"
                "</Blob>"
            )
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<EnumerationResults>"
            f"<Blobs>{''.join(blobs_xml)}</Blobs>"
            f"<NextMarker>{next_marker}</NextMarker>"
            "</EnumerationResults>"
        )
        return httpx.Response(200, text=xml, headers={"Content-Type": "application/xml"})

    def _handle_tags(self, key: str) -> httpx.Response:
        if key in self.fail_tag_keys:
            return httpx.Response(500, text="TaggingFailure")
        obj = self.objects.get(key)
        if obj is None:
            return httpx.Response(404, text="NoSuchKey")
        tags_xml = "".join(
            f"<Tag><Key>{k}</Key><Value>{v}</Value></Tag>" for k, v in obj.tags.items()
        )
        if self.provider == "azure_blob":
            xml = f'<?xml version="1.0" encoding="UTF-8"?><Tags><TagSet>{tags_xml}</TagSet></Tags>'
        else:
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                f"<Tagging><TagSet>{tags_xml}</TagSet></Tagging>"
            )
        return httpx.Response(200, text=xml, headers={"Content-Type": "application/xml"})

    def _handle_get(self, key: str) -> httpx.Response:
        self.get_keys.append(key)
        if key in self.rate_limit_once_keys:
            self.rate_limit_once_keys.remove(key)
            return httpx.Response(429, headers={"Retry-After": "0"}, text="SlowDown")
        if key in self.fail_get_keys:
            return httpx.Response(500, text="InternalError")
        obj = self.objects.get(key)
        if obj is None:
            return httpx.Response(404, text="NoSuchKey")
        headers: dict[str, str] = {
            "Content-Type": obj.content_type,
            "ETag": f'"{obj.etag}"',
            "Last-Modified": obj.last_modified,
        }
        if obj.declared_content_length is not None:
            headers["Content-Length"] = str(obj.declared_content_length)
        meta_prefix = (
            "x-ms-meta-"
            if self.provider == "azure_blob"
            else "x-goog-meta-"
            if self.provider == "gcs"
            else "x-amz-meta-"
        )
        for mk, mv in obj.metadata.items():
            headers[f"{meta_prefix}{mk}"] = mv
        return httpx.Response(200, content=obj.body, headers=headers)


def _source(
    *,
    provider: str = "s3",
    bucket: str = "acme-docs",
    endpoint_url: str | None = "https://s3.us-east-1.amazonaws.com",
    prefixes: list[str] | None = None,
    acl_policy: dict[str, object] | None = None,
    fetch_object_tags: bool = False,
    max_object_bytes: int | None = None,
    include_extensions: list[str] | None = None,
    tenant_id: uuid.UUID | None = None,
) -> Source:
    raw_cfg: dict[str, object] = {
        "provider": provider,
        "bucket": bucket,
        "fetch_object_tags": fetch_object_tags,
    }
    if endpoint_url is not None:
        raw_cfg["endpoint_url"] = endpoint_url
    if prefixes is not None:
        raw_cfg["prefixes"] = prefixes
    if acl_policy is not None:
        raw_cfg["acl_policy"] = acl_policy
    if max_object_bytes is not None:
        raw_cfg["max_object_bytes"] = max_object_bytes
    if include_extensions is not None:
        raw_cfg["include_extensions"] = include_extensions
    normalized = CONNECTOR.validate_config(raw_cfg)
    now = datetime.now(UTC)
    return Source(
        id=uuid.uuid4(),
        tenant_id=tenant_id or uuid.uuid4(),
        owner_id=ALICE_ID,
        type="s3_bucket",
        config=normalized,
        status=SourceStatus.PENDING,
        indexed_count=0,
        last_synced_at=None,
        last_error=None,
        created_at=now,
        updated_at=now,
    )


@contextlib.asynccontextmanager
async def _http_client(
    fake: FakeS3Server, monkeypatch: pytest.MonkeyPatch | None = None
) -> AsyncIterator[httpx.AsyncClient]:
    if monkeypatch is not None:
        monkeypatch.setattr(net_egress, "resolve_safe_ip", lambda host: "52.216.10.20")
        monkeypatch.setattr(net_egress, "pin_url_to_ip", lambda url, ip: url)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(fake.handler),
        timeout=5.0,
        follow_redirects=False,
    )
    try:
        yield client
    finally:
        await client.aclose()


async def _drain(pages: AsyncIterator[SyncPage]) -> list[SyncPage]:
    return [page async for page in pages]


# --- 1. Registration & Capabilities -----------------------------------------


def test_connector_registers_and_declares_capabilities() -> None:
    assert "s3_bucket" in registered_types()
    assert get_connector("s3_bucket") is CONNECTOR
    assert CONNECTOR is S3BucketConnector
    assert get_oauth_spec(CONNECTOR) is None
    assert get_fetch_changes(CONNECTOR) is not None
    assert get_map_acl(CONNECTOR) is not None


# --- 2. Config Validation & SSRF Pre-Check (INV-8) --------------------------


@pytest.mark.parametrize(
    "config,expected_provider,expected_path_style",
    [
        ({"bucket": "my-s3-bucket"}, "s3", False),
        (
            {"provider": "gcs", "bucket": "my-gcs-bucket", "prefixes": ["docs/", "docs/"]},
            "gcs",
            True,
        ),
        (
            {
                "provider": "r2",
                "bucket": "my-r2-bucket",
                "endpoint_url": "https://acct.r2.cloudflarestorage.com/",
            },
            "r2",
            True,
        ),
        (
            {
                "provider": "minio",
                "bucket": "corp-files",
                "endpoint_url": "https://minio.acme.test:9000",
            },
            "minio",
            True,
        ),
        (
            {
                "provider": "azure_blob",
                "bucket": "knowledge-base",
                "endpoint_url": "https://acme.blob.core.windows.net",
                "include_extensions": ["pdf", ".MD"],
            },
            "azure_blob",
            True,
        ),
    ],
)
def test_validate_config_supports_all_cloud_providers(
    config: dict[str, object], expected_provider: str, expected_path_style: bool
) -> None:
    normalized = CONNECTOR.validate_config(config)
    assert normalized["provider"] == expected_provider
    assert normalized["path_style"] is expected_path_style
    # Deduplicated prefixes and normalized lowercase dotted extensions.
    if "prefixes" in config:
        assert normalized["prefixes"] == ["docs/"]
    if "include_extensions" in config:
        assert normalized["include_extensions"] == [".pdf", ".md"]
    # Strictly JSON-portable round trip.
    assert json.loads(json.dumps(normalized, allow_nan=False)) == normalized


@pytest.mark.parametrize(
    "bad_config,expected_code",
    [
        ({}, "invalid_config"),
        ({"bucket": "UPPERCASE"}, "invalid_config"),
        ({"bucket": "a"}, "invalid_config"),
        ({"bucket": "bad..bucket"}, "invalid_config"),
        ({"bucket": "192.168.1.1"}, "invalid_config"),
        ({"provider": "dropbox", "bucket": "acme-docs"}, "invalid_config"),
        ({"provider": "r2", "bucket": "acme-docs"}, "invalid_config"),
        ({"provider": "minio", "bucket": "acme-docs"}, "invalid_config"),
        ({"provider": "azure_blob", "bucket": "acme-docs"}, "invalid_config"),
        (
            {"provider": "s3", "bucket": "acme-docs", "endpoint_url": "http://s3.amazonaws.com"},
            "url_blocked",
        ),
        (
            {"provider": "s3", "bucket": "acme-docs", "endpoint_url": "file:///etc/passwd"},
            "url_blocked",
        ),
        (
            {
                "provider": "s3",
                "bucket": "acme-docs",
                "endpoint_url": "https://user:pass@s3.amazonaws.com",
            },
            "url_blocked",
        ),
        (
            {"provider": "s3", "bucket": "acme-docs", "endpoint_url": "https://127.0.0.1:9000"},
            "url_blocked",
        ),
        (
            {
                "provider": "s3",
                "bucket": "acme-docs",
                "endpoint_url": "https://169.254.169.254/latest/meta-data",
            },
            "url_blocked",
        ),
        (
            {"provider": "s3", "bucket": "acme-docs", "endpoint_url": "https://10.0.0.5:9000"},
            "url_blocked",
        ),
        (
            {"provider": "s3", "bucket": "acme-docs", "endpoint_url": "https://[::1]:9000"},
            "url_blocked",
        ),
        (
            {
                "provider": "s3",
                "bucket": "acme-docs",
                "endpoint_url": "https://s3.amazonaws.com?sig=secret",
            },
            "url_blocked",
        ),
        ({"bucket": "acme-docs", "prefixes": []}, "invalid_config"),
        ({"bucket": "acme-docs", "prefixes": ["/leading-slash"]}, "invalid_config"),
        ({"bucket": "acme-docs", "prefixes": ["docs/../secrets"]}, "invalid_config"),
        ({"bucket": "acme-docs", "max_object_bytes": 0}, "invalid_config"),
        ({"bucket": "acme-docs", "max_object_bytes": True}, "invalid_config"),
        ({"bucket": "acme-docs", "include_extensions": [".exe"]}, "invalid_config"),
        ({"bucket": "acme-docs", "unknown_field": 1}, "invalid_config"),
        ({"bucket": "acme-docs", "acl_policy": {"bad_key": []}}, "invalid_config"),
    ],
)
def test_validate_config_rejects_malformed_and_ssrf_inputs(
    bad_config: dict[str, object], expected_code: str
) -> None:
    with pytest.raises(ConnectorConfigError) as exc_info:
        CONNECTOR.validate_config(bad_config)
    assert exc_info.value.code == expected_code


# --- 3. Fetch-Time SSRF Egress Guard ----------------------------------------


async def test_fetch_time_ssrf_blocks_private_dns_and_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeS3Server()
    fake.put("docs/a.txt", b"hello")
    source = _source(endpoint_url="https://storage.internal.test")

    # 1. DNS resolves to cloud metadata IP -> blocked before any HTTP request leaves.
    def _resolve_metadata(_host: str) -> str:
        raise net_egress.EgressBlockedError("host resolves to metadata 169.254.169.254")

    monkeypatch.setattr(net_egress, "resolve_safe_ip", _resolve_metadata)
    async with _http_client(fake) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.sync(source, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert exc_info.value.code == "url_blocked"
        assert fake.requests == []

    # 2. Public IP resolves, but server answers 302 redirect -> refused as url_blocked.
    fake.redirect_keys["docs/a.txt"] = "http://169.254.169.254/latest/meta-data"
    async with _http_client(fake, monkeypatch) as http:
        with pytest.raises(ConnectorError) as exc_info:
            await CONNECTOR.sync(source, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
        assert exc_info.value.code == "url_blocked"


# --- 4. Full Prefix Sync, Pagination, Providers & Object Filtering ----------


async def test_full_prefix_sync_handles_formats_pagination_and_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeS3Server()
    fake.page_size = 2  # Force multi-page ListObjectsV2 pagination.
    fake.put("docs/", b"", etag="dir-marker")  # Folder marker skipped silently.
    fake.put(
        "docs/readme.md",
        b"# Guide\n\nWelcome to Lumen.",
        etag="etag-md",
        content_type="text/markdown",
        metadata={"lumen-acl-users": "alice@acme.test"},
    )
    fake.put(
        "docs/page.html",
        b"<html><head><style>.x{}</style><script>alert(1)</script></head>"
        b"<body><h1>Title</h1><p>Body text</p></body></html>",
        etag="etag-html",
        content_type="text/html",
    )
    fake.put(
        "docs/report.pdf",
        b"%PDF-1.7 sample pdf bytes",
        etag="etag-pdf",
        content_type="application/pdf",
    )
    fake.put(
        "docs/spec.docx",
        b"PK\x03\x04docx-bytes",
        etag="etag-docx",
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    fake.put(
        "docs/photo.png",
        b"\x89PNG binary image",
        etag="etag-png",
        content_type="image/png",
    )
    fake.put(
        "docs/huge_declared.txt",
        b"x" * 10,
        etag="etag-huge-1",
        declared_size=5000,  # Exceeds max_object_bytes=1024 at listing time.
    )
    fake.put(
        "docs/huge_streamed.txt",
        b"y" * 2000,  # Declared size small in listing, but actual streamed body > 1024!
        etag="etag-huge-2",
        declared_size=500,
    )
    fake.put("other/outside.txt", b"should not be synced", etag="etag-other")
    # Simulate one transient 429 retry on docs/readme.md.
    fake.rate_limit_once_keys.add("docs/readme.md")

    source = _source(
        prefixes=["docs/"],
        max_object_bytes=1024,
        acl_policy={
            "grants": [
                {"type": "user", "action": "s3:GetObject", "email": "alice@acme.test"},
                {"type": "user", "action": "s3:GetObject", "email": "bob@acme.test"},
            ]
        },
    )

    async with _http_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(source, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert isinstance(result, FullSyncResult)
    assert result.baseline_cursor is not None
    # photo.png (unsupported) + huge_declared.txt + huge_streamed.txt = 3 skipped
    assert result.skipped_count == 3
    by_ext_id = {doc.external_id: doc for doc in result.docs}
    assert set(by_ext_id) == {
        "s3:acme-docs:docs/readme.md",
        "s3:acme-docs:docs/page.html",
        "s3:acme-docs:docs/report.pdf",
        "s3:acme-docs:docs/spec.docx",
    }
    # Unsupported & declared-oversize objects were NEVER downloaded over GetObject!
    assert "docs/photo.png" not in fake.get_keys
    assert "docs/huge_declared.txt" not in fake.get_keys

    # Markdown text + narrowed object metadata ACL (Alice only, Bob excluded!).
    md_doc = by_ext_id["s3:acme-docs:docs/readme.md"]
    assert md_doc.text == "# Guide\n\nWelcome to Lumen."
    assert md_doc.data is None
    assert md_doc.mime_type == "text/markdown"
    assert md_doc.acl is not None
    assert md_doc.acl.principals == frozenset({f"user:{ALICE_ID}"})
    assert {"bucket:acme-docs", "prefix:", "prefix:docs/"} <= md_doc.acl.scope_ids

    # HTML stripped scripts/styles and inherited bucket policy (Alice + Bob).
    html_doc = by_ext_id["s3:acme-docs:docs/page.html"]
    assert "alert(1)" not in html_doc.text
    assert "Title" in html_doc.text and "Body text" in html_doc.text
    assert html_doc.acl is not None
    assert html_doc.acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})

    # Binary PDF & DOCX pass raw bytes through with exact MIME types.
    pdf_doc = by_ext_id["s3:acme-docs:docs/report.pdf"]
    assert pdf_doc.data == b"%PDF-1.7 sample pdf bytes"
    assert pdf_doc.text == ""
    assert pdf_doc.mime_type == "application/pdf"
    docx_doc = by_ext_id["s3:acme-docs:docs/spec.docx"]
    assert docx_doc.data == b"PK\x03\x04docx-bytes"
    assert (
        docx_doc.mime_type
        == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )


async def test_azure_blob_sync_extracts_inline_metadata_and_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeS3Server(provider="azure_blob", bucket="kb-container")
    fake.put(
        "handbook/policy.txt",
        b"Remote work policy.",
        etag="0x8DC1",
        last_modified="Sat, 18 Jul 2026 10:00:00 GMT",
        content_type="text/plain",
        tags={"lumen-acl-users": "alice@acme.test", "lumen-acl-inherit": "false"},
    )
    source = _source(
        provider="azure_blob",
        bucket="kb-container",
        endpoint_url="https://acme.blob.core.windows.net",
        prefixes=["handbook/"],
    )
    async with _http_client(fake, monkeypatch) as http:
        result = await CONNECTOR.sync(source, ConnectorRun(http=http, acl_context=DEFAULT_CTX))

    assert len(result.docs) == 1
    doc = result.docs[0]
    assert doc.external_id == "s3:kb-container:handbook/policy.txt"
    assert doc.text == "Remote work policy."
    assert doc.modified_at == datetime(2026, 7, 18, 10, 0, tzinfo=UTC)
    assert doc.acl is not None
    assert doc.acl.principals == frozenset({f"user:{ALICE_ID}"})


# --- 5. ETag + LastModified Incremental Sync & Deleted Reconciliation -------


async def test_incremental_sync_detects_etag_changes_additions_and_deletions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeS3Server()
    fake.put(
        "docs/unchanged.txt",
        b"static content",
        etag="etag-same",
        last_modified="2026-07-18T10:00:00Z",
    )
    fake.put("docs/updated.txt", b"version 1", etag="etag-v1", last_modified="2026-07-18T10:00:00Z")
    fake.put("docs/removed.txt", b"goodbye", etag="etag-rm", last_modified="2026-07-18T10:00:00Z")

    source = _source(
        prefixes=["docs/"],
        acl_policy={"grants": [{"type": "public", "action": "s3:GetObject"}]},
    )

    async with _http_client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        initial = await CONNECTOR.sync(source, run)
        assert initial.baseline_cursor is not None
        assert len(initial.docs) == 3

        # Mutate the bucket: update 1 ETag, add 1 key, delete 1 key, leave 1 unchanged.
        fake.get_keys.clear()
        fake.put(
            "docs/updated.txt", b"version 2", etag="etag-v2", last_modified="2026-07-18T11:00:00Z"
        )
        fake.put(
            "docs/added.md", b"# New Doc", etag="etag-new", last_modified="2026-07-18T11:05:00Z"
        )
        fake.delete("docs/removed.txt")

        pages = await _drain(CONNECTOR.fetch_changes(source, initial.baseline_cursor, run))

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert page.deleted_external_ids == frozenset({"s3:acme-docs:docs/removed.txt"})
    upserted_ids = {doc.external_id for doc in page.upserts}
    assert upserted_ids == {
        "s3:acme-docs:docs/updated.txt",
        "s3:acme-docs:docs/added.md",
    }
    # CRITICAL: unchanged object was NOT re-downloaded over GetObject!
    assert "docs/unchanged.txt" not in fake.get_keys
    assert set(fake.get_keys) == {"docs/updated.txt", "docs/added.md"}

    # Feeding next_cursor straight back in yields 0 upserts, 0 deletions, 0 GetObjects.
    fake.get_keys.clear()
    async with _http_client(fake, monkeypatch) as http:
        pages2 = await _drain(
            CONNECTOR.fetch_changes(
                source, page.next_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert len(pages2) == 1
    assert pages2[0].upserts == ()
    assert pages2[0].deleted_external_ids == frozenset()
    assert fake.get_keys == []


async def test_cursor_expiry_and_fault_distinction(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeS3Server()
    fake.expired_tokens.add("tok-410")
    fake.fault_tokens.add("tok-500")
    source = _source(prefixes=["docs/"])

    bad_cursors = [
        "not-json",
        json.dumps(
            {"v": 99, "provider": "s3", "bucket": "acme-docs", "prefixes": ["docs/"], "objects": {}}
        ),
        json.dumps(
            {
                "v": 1,
                "provider": "s3",
                "bucket": "other-bucket",
                "prefixes": ["docs/"],
                "objects": {},
            }
        ),
        json.dumps(
            {"v": 1, "provider": "s3", "bucket": "acme-docs", "prefixes": ["other/"], "objects": {}}
        ),
        json.dumps(
            {
                "v": 1,
                "provider": "s3",
                "bucket": "acme-docs",
                "prefixes": ["docs/"],
                "objects": {},
                "continuation_token": "tok-410",
            }
        ),
    ]
    async with _http_client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        for bad in bad_cursors:
            with pytest.raises(CursorExpiredError):
                await _drain(CONNECTOR.fetch_changes(source, bad, run))

        # HTTP 500 during listing raises ConnectorError(code="s3_api_error"),
        # NOT CursorExpiredError.
        fault_cursor = json.dumps(
            {
                "v": 1,
                "provider": "s3",
                "bucket": "acme-docs",
                "prefixes": ["docs/"],
                "objects": {},
                "continuation_token": "tok-500",
            }
        )
        with pytest.raises(ConnectorError) as exc_info:
            await _drain(CONNECTOR.fetch_changes(source, fault_cursor, run))
        assert not isinstance(exc_info.value, CursorExpiredError)
        assert exc_info.value.code == "s3_api_error"


# --- 6. Prefix Policy Cascade & Fail-Closed Incomplete Signals (ADR-0019 §3) -


async def test_prefix_policy_manifest_cascade_refreshes_descendants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeS3Server()
    fake.put(
        "finance/.lumen-acl.json",
        json.dumps(
            {
                "grants": [
                    {"type": "user", "action": "s3:GetObject", "email": "alice@acme.test"},
                    {"type": "user", "action": "s3:GetObject", "email": "bob@acme.test"},
                ]
            }
        ).encode(),
        etag="pol-v1",
    )
    fake.put("finance/budget.txt", b"FY26 budget", etag="doc-1")
    source = _source(prefixes=[""])

    async with _http_client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        initial = await CONNECTOR.sync(source, run)
        assert initial.baseline_cursor is not None
        assert initial.docs[0].acl is not None
        assert initial.docs[0].acl.principals == frozenset({f"user:{ALICE_ID}", f"user:{BOB_ID}"})

        # Revoke Bob in the prefix policy manifest (object ETag unchanged!).
        fake.put(
            "finance/.lumen-acl.json",
            json.dumps(
                {"grants": [{"type": "user", "action": "s3:GetObject", "email": "alice@acme.test"}]}
            ).encode(),
            etag="pol-v2",
        )
        pages = await _drain(CONNECTOR.fetch_changes(source, initial.baseline_cursor, run))

    assert len(pages) == 1
    page = pages[0]
    assert page.integrity is PageIntegrity.COMPLETE
    assert "prefix:finance/" in page.stale_scope_ids
    assert len(page.upserts) == 1
    assert page.upserts[0].external_id == "s3:acme-docs:finance/budget.txt"
    assert page.upserts[0].acl is not None
    # Bob was revoked via cascade re-examination!
    assert page.upserts[0].acl.principals == frozenset({f"user:{ALICE_ID}"})


async def test_prefix_cascade_fails_closed_on_enum_error_and_budget_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Enumeration failure during cascade re-examination -> INCOMPLETE
    fake = FakeS3Server()
    fake.put(
        "finance/.lumen-acl.json",
        json.dumps({"grants": [{"type": "public", "action": "s3:GetObject"}]}).encode(),
        etag="pol-v2",
    )
    fake.put("finance/a.txt", b"secret", etag="doc-1")
    fake.fail_prefix_listings.add("finance/")
    source = _source(prefixes=[""])
    cursor = json.dumps(
        {
            "v": 1,
            "provider": "s3",
            "bucket": "acme-docs",
            "prefixes": [""],
            "objects": {
                "finance/a.txt": {"etag": "doc-1", "last_modified": "2026-07-18T10:00:00Z"}
            },
            "policies": {
                "finance/.lumen-acl.json": {
                    "etag": "pol-v1",
                    "last_modified": "2026-07-18T10:00:00Z",
                }
            },
        }
    )
    async with _http_client(fake, monkeypatch) as http:
        pages = await _drain(
            CONNECTOR.fetch_changes(
                source, cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert pages[0].integrity is PageIntegrity.INCOMPLETE
    assert "prefix:finance/" in pages[0].stale_scope_ids

    # 2. Budget exhaustion -> INCOMPLETE
    big_fake = FakeS3Server()
    big_fake.put(
        "finance/.lumen-acl.json",
        json.dumps({"grants": [{"type": "public", "action": "s3:GetObject"}]}).encode(),
        etag="pol-v2",
    )
    prior_objects: dict[str, dict[str, str]] = {}
    for idx in range(_CASCADE_REFETCH_BUDGET + 2):
        key = f"finance/doc-{idx:04d}.txt"
        big_fake.put(key, b"content", etag=f"e-{idx}")
        prior_objects[key] = {"etag": f"e-{idx}", "last_modified": "2026-07-18T10:00:00Z"}
    big_cursor = json.dumps(
        {
            "v": 1,
            "provider": "s3",
            "bucket": "acme-docs",
            "prefixes": [""],
            "objects": prior_objects,
            "policies": {
                "finance/.lumen-acl.json": {
                    "etag": "pol-v1",
                    "last_modified": "2026-07-18T10:00:00Z",
                }
            },
        }
    )
    async with _http_client(big_fake, monkeypatch) as http:
        big_pages = await _drain(
            CONNECTOR.fetch_changes(
                source, big_cursor, ConnectorRun(http=http, acl_context=DEFAULT_CTX)
            )
        )
    assert big_pages[0].integrity is PageIntegrity.INCOMPLETE
    assert "prefix:finance/" in big_pages[0].stale_scope_ids


async def test_failed_object_tag_fetch_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeS3Server()
    fake.put("docs/secret.txt", b"confidential", etag="e1")
    fake.fail_tag_keys.add("docs/secret.txt")
    source = _source(
        prefixes=["docs/"],
        fetch_object_tags=True,
        acl_policy={"grants": [{"type": "public", "action": "s3:GetObject"}]},
    )

    async with _http_client(fake, monkeypatch) as http:
        run = ConnectorRun(http=http, acl_context=DEFAULT_CTX)
        # Full sync skips the object rather than ingesting it with unknown tags.
        result = await CONNECTOR.sync(source, run)
        assert result.docs == ()
        assert result.skipped_count == 1

        # Incremental sync emits INCOMPLETE when tag fetch fails on a changed object.
        empty_cursor = json.dumps(
            {
                "v": 1,
                "provider": "s3",
                "bucket": "acme-docs",
                "prefixes": ["docs/"],
                "objects": {},
                "policies": {},
            }
        )
        pages = await _drain(CONNECTOR.fetch_changes(source, empty_cursor, run))
        assert pages[0].integrity is PageIntegrity.INCOMPLETE
        assert pages[0].upserts == ()


# --- 7. ACL Isolation Negative Tests (INV-1 / INV-2) ------------------------


def test_acl_fail_closed_and_cross_tenant_isolation() -> None:
    # Missing keys / malformed inputs -> nobody.
    assert map_acl({}, DEFAULT_CTX) == frozenset()
    assert map_acl({"bucket_grants": []}, DEFAULT_CTX) == frozenset()
    assert map_acl({"object_grants": []}, DEFAULT_CTX) == frozenset()
    assert (
        map_acl({"bucket_grants": [], "object_grants": [], "acl_incomplete": True}, DEFAULT_CTX)
        == frozenset()
    )
    assert (
        map_acl({"bucket_grants": [], "object_grants": [], "inherit_policy": "yes"}, DEFAULT_CTX)
        == frozenset()
    )

    # Cross-tenant isolation (INV-1): a different tenant's AclMappingContext
    # never maps principals belonging to Tenant A.
    tenant_b_ctx = AclMappingContext(
        email_to_user_id={"charlie@other-tenant.test": CHARLIE_ID},
        evaluated_at=DEFAULT_CTX.evaluated_at,
    )
    tenant_a_payload: dict[str, object] = {
        "bucket_grants": [
            {"type": "user", "action": "s3:GetObject", "email": "alice@acme.test"},
        ],
        "object_grants": [],
    }
    assert map_acl(tenant_a_payload, DEFAULT_CTX) == frozenset({f"user:{ALICE_ID}"})
    assert map_acl(tenant_a_payload, tenant_b_ctx) == frozenset()

    # Object allow-list metadata narrows public bucket down to Alice only (INV-2).
    narrowed = extract_object_acl_inputs(
        metadata={"lumen-acl-users": "alice@acme.test, unattested@acme.test"},
        tags={},
    )
    assert map_acl(
        {"bucket_grants": [{"type": "public", "action": "s3:GetObject"}], **narrowed},
        DEFAULT_CTX,
    ) == frozenset({f"user:{ALICE_ID}"})

    # Group-only / domain-only / expired / revoked / metadata-only tags fail closed!
    for bad_meta in (
        {"lumen-acl-groups": "execs"},
        {"lumen-acl-domains": "acme.test"},
        {"lumen-acl-users": "alice@acme.test", "lumen-acl-expires": "2030-01-01T00:00:00Z"},
        {"lumen-acl-users": "alice@acme.test", "lumen-acl-view": "metadata"},
        {"lumen-acl-users": "alice@acme.test", "lumen-acl-revoked": "true"},
        {"lumen-acl-inherit": "maybe"},
        {"lumen-acl-public": "maybe"},
    ):
        extracted = extract_object_acl_inputs(bad_meta, {})
        assert (
            map_acl(
                {"bucket_grants": [{"type": "public", "action": "s3:GetObject"}], **extracted},
                DEFAULT_CTX,
            )
            == frozenset()
        ), f"failed to deny for metadata {bad_meta!r}"

    # Malformed policy manifest returns None (fail closed).
    assert parse_policy_manifest(b"{bad-json") is None
    assert parse_policy_manifest(b'{"grants": "not-a-list"}') is None
    assert parse_policy_manifest(b'{"grants": [123]}') is None


# --- 8. Health Probe & Direct Conformance Checks ----------------------------


async def test_health_reports_healthy_and_fault_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeS3Server()
    source = _source()

    async with _http_client(fake, monkeypatch) as http:
        ok = await CONNECTOR.health(source, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert ok.healthy is True
    assert ok.detail == "s3:acme-docs"

    fake.fail_all = True
    async with _http_client(fake, monkeypatch) as http:
        bad = await CONNECTOR.health(source, ConnectorRun(http=http, acl_context=DEFAULT_CTX))
    assert bad.healthy is False
    assert bad.detail == "ConnectorError"


def test_html_extractor_and_conformance_prohibitions() -> None:
    assert extract_html_text("") == ""
    assert extract_html_text("<p>Hello</p><script>x()</script><p>World</p>") == "Hello\n\nWorld"
    kit.check_protocol_surface(CONNECTOR, expected_name="s3_bucket")
    kit.check_domain_types_only(CONNECTOR)
    check_execution_context_prohibitions(connector_package_path("s3_bucket"))
