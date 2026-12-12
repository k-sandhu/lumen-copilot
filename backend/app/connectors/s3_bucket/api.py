"""Thin Cloud Object Storage REST helpers — plain httpx, SSRF-guarded (ADR-0019 §4).

Every function takes the framework-supplied ``httpx.AsyncClient`` (``run.http``)
and routes every request through the shared :mod:`app.net.egress` SSRF guard
(https-only, resolve-all/reject-any off the event loop, IP-pinning with
preserved ``Host`` header and TLS SNI, redirects refused). No vendor SDK
(``boto3``, ``google-cloud-storage``, ``azure-storage-blob``) is imported and
nothing vendor-typed escapes to callers (ADR-0004).

Supported wire protocols:

* **S3-compatible REST** (``s3``, ``gcs``, ``r2``, ``minio``):
  - ``GET {bucket_base}?list-type=2&prefix=...`` (``ListObjectsV2``);
  - ``GET {bucket_base}/{key}`` (``GetObject``, streamed under a byte cap);
  - ``GET {bucket_base}/{key}?tagging`` (``GetObjectTagging``).
* **Azure Blob Storage REST** (``azure_blob``):
  - ``GET {bucket_base}?restype=container&comp=list&include=metadata,tags``;
  - ``GET {bucket_base}/{key}`` (``Get Blob``, streamed under a byte cap);
  - ``GET {bucket_base}/{key}?comp=tags`` (``Get Blob Tags``).
"""

from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlencode, urlsplit

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError
from app.net.egress import EgressBlockedError, pin_url_to_ip, resolve_safe_ip_async

# Bounded throttle handling (HTTP 429) and ceiling on Retry-After waits.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Listing page size and pagination safety guard against misbehaving endpoints.
_DEFAULT_PAGE_SIZE = 1000
_MAX_PAGINATION_PAGES = 200

# Stream chunk size for bounded GetObject downloads.
_STREAM_CHUNK_BYTES = 64 * 1024

# Metadata header prefixes across AWS S3, GCS S3-interop, and Azure Blob.
_META_HEADER_PREFIXES = ("x-amz-meta-", "x-goog-meta-", "x-ms-meta-")

# Defensive limit on XML listing/tagging response bodies (10 MiB).
_MAX_XML_BYTES = 10 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ObjectSummary:
    """One object entry from a bucket/container listing (domain-internal)."""

    key: str
    etag: str
    last_modified: str
    size: int
    content_type: str | None = None
    metadata: tuple[tuple[str, str], ...] = ()
    tags: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class ListPage:
    """One paginated listing response from S3 ListObjectsV2 or Azure List Blobs."""

    objects: tuple[ObjectSummary, ...]
    next_token: str | None
    is_truncated: bool


@dataclass(frozen=True, slots=True)
class DownloadedObject:
    """One downloaded object body + normalized response headers."""

    data: bytes
    content_type: str
    etag: str | None
    last_modified: str | None
    metadata: tuple[tuple[str, str], ...]


def build_bucket_base_url(
    *,
    provider: str,
    bucket: str,
    endpoint_url: str | None,
    region: str,
    path_style: bool,
) -> str:
    """Build the canonical HTTPS base URL for a bucket or Azure container."""
    safe_bucket = quote(bucket, safe="")
    if endpoint_url:
        base = endpoint_url.rstrip("/")
        if provider == "azure_blob" or path_style:
            return f"{base}/{safe_bucket}"
        parts = urlsplit(base)
        host = parts.hostname or ""
        port_part = f":{parts.port}" if parts.port is not None else ""
        path_part = parts.path.rstrip("/")
        return f"https://{safe_bucket}.{host}{port_part}{path_part}"

    if provider == "gcs":
        return f"https://storage.googleapis.com/{safe_bucket}"
    if path_style:
        return f"https://s3.{region}.amazonaws.com/{safe_bucket}"
    return f"https://{safe_bucket}.s3.{region}.amazonaws.com"


def build_object_url(bucket_base_url: str, key: str) -> str:
    """Build the canonical HTTPS URL for one object key inside ``bucket_base_url``."""
    safe_key = quote(key, safe="/-_.~")
    return f"{bucket_base_url.rstrip('/')}/{safe_key}"


def _retry_after_seconds(response: httpx.Response) -> float:
    raw = response.headers.get("Retry-After", "1")
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 1.0
    return max(0.0, min(seconds, _MAX_RETRY_AFTER_SECONDS))


async def _prepare_guarded_target(
    url: str,
    *,
    params: dict[str, str] | None = None,
) -> tuple[str, dict[str, str], dict[str, object]]:
    """Apply the shared SSRF guard (https, resolve-all/reject-any, IP pin)."""
    full_url = f"{url}?{urlencode(params)}" if params else url
    parts = urlsplit(full_url)
    if parts.scheme.lower() != "https" or not parts.hostname or "@" in parts.netloc:
        raise ConnectorError(
            "object storage endpoint must be a plain https:// URL without userinfo",
            code="url_blocked",
        )
    host = parts.hostname.casefold()
    try:
        safe_ip = await resolve_safe_ip_async(host)
    except EgressBlockedError as exc:
        raise ConnectorError(str(exc), code="url_blocked") from exc

    pinned = pin_url_to_ip(full_url, safe_ip)
    headers = {"Host": parts.netloc}
    extensions: dict[str, object] = {"sni_hostname": host}
    return pinned, headers, extensions


async def _guarded_get(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    allow_404: bool = False,
) -> httpx.Response | None:
    """One SSRF-guarded GET with bounded 429 retry; never follows redirects."""
    pinned, headers, extensions = await _prepare_guarded_target(url, params=params)
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(
                pinned,
                headers=headers,
                extensions=extensions,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"s3 storage endpoint unreachable: {type(exc).__name__}",
                code="s3_unreachable",
            ) from exc

        if response.is_redirect:
            raise ConnectorError(
                "object storage endpoint attempted an unverified redirect",
                code="url_blocked",
            )
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("object storage listing token expired (HTTP 410)")
        if allow_404 and response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise ConnectorError(
                f"object storage api returned {response.status_code}",
                code="s3_api_error",
            )
        return response

    raise ConnectorError(
        f"object storage api returned {last_status}",
        code="s3_rate_limited",
    )


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _parse_xml_root(body: bytes) -> ET.Element:
    """Parse XML safely, rejecting DOCTYPE/ENTITY declarations and oversized payloads."""
    if len(body) > _MAX_XML_BYTES:
        raise ConnectorError("object storage xml response exceeded size limit", code="s3_api_error")
    lower_head = body[:2048].lower()
    if b"<!doctype" in lower_head or b"<!entity" in lower_head:
        raise ConnectorError(
            "object storage xml contained forbidden DTD/ENTITY", code="s3_api_error"
        )
    try:
        return ET.fromstring(body)
    except ET.ParseError as exc:
        raise ConnectorError(
            "object storage api returned malformed XML", code="s3_api_error"
        ) from exc


def _child_text(element: ET.Element, name: str) -> str | None:
    for child in element:
        if _strip_ns(child.tag) == name:
            return child.text
    return None


def _normalize_etag(raw: str | None) -> str:
    if not raw:
        return ""
    return raw.strip().strip('"')


def normalize_timestamp(raw: str | None) -> str:
    """Normalize ISO-8601 or RFC-2822 timestamps into canonical UTC ISO-8601."""
    if not raw or not raw.strip():
        return ""
    trimmed = raw.strip()
    try:
        parsed = datetime.fromisoformat(trimmed.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(trimmed)
        except (TypeError, ValueError):
            return trimmed
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_s3_list_xml(body: bytes) -> ListPage:
    """Parse an S3 ``ListObjectsV2`` ``<ListBucketResult>`` XML response."""
    root = _parse_xml_root(body)
    if _strip_ns(root.tag) != "ListBucketResult":
        raise ConnectorError(
            f"unexpected S3 listing root element {_strip_ns(root.tag)!r}",
            code="s3_api_error",
        )
    objects: list[ObjectSummary] = []
    for child in root:
        if _strip_ns(child.tag) != "Contents":
            continue
        key = _child_text(child, "Key")
        if not key:
            continue
        etag = _normalize_etag(_child_text(child, "ETag"))
        last_modified = normalize_timestamp(_child_text(child, "LastModified"))
        raw_size = _child_text(child, "Size") or "0"
        try:
            size = int(raw_size)
        except ValueError:
            size = 0
        if size < 0:
            size = 0
        objects.append(
            ObjectSummary(
                key=key,
                etag=etag,
                last_modified=last_modified,
                size=size,
            )
        )
    truncated_text = (_child_text(root, "IsTruncated") or "false").strip().lower()
    is_truncated = truncated_text == "true"
    next_token = _child_text(root, "NextContinuationToken")
    if next_token is not None:
        next_token = next_token.strip() or None
    return ListPage(
        objects=tuple(objects),
        next_token=next_token,
        is_truncated=is_truncated and next_token is not None,
    )


def _parse_azure_list_xml(body: bytes) -> ListPage:
    """Parse an Azure Blob Storage ``<EnumerationResults>`` XML response."""
    root = _parse_xml_root(body)
    if _strip_ns(root.tag) != "EnumerationResults":
        raise ConnectorError(
            f"unexpected Azure Blob listing root element {_strip_ns(root.tag)!r}",
            code="s3_api_error",
        )
    objects: list[ObjectSummary] = []
    blobs_el: ET.Element | None = None
    for child in root:
        if _strip_ns(child.tag) == "Blobs":
            blobs_el = child
            break
    if blobs_el is not None:
        for blob in blobs_el:
            if _strip_ns(blob.tag) != "Blob":
                continue
            key = _child_text(blob, "Name")
            if not key:
                continue
            etag = ""
            last_modified = ""
            size = 0
            content_type: str | None = None
            metadata_items: list[tuple[str, str]] = []
            tag_items: list[tuple[str, str]] = []
            for section in blob:
                sec_name = _strip_ns(section.tag)
                if sec_name == "Properties":
                    etag = _normalize_etag(_child_text(section, "Etag"))
                    last_modified = normalize_timestamp(_child_text(section, "Last-Modified"))
                    raw_len = _child_text(section, "Content-Length") or "0"
                    try:
                        size = max(0, int(raw_len))
                    except ValueError:
                        size = 0
                    ct = _child_text(section, "Content-Type")
                    content_type = ct.strip() if ct else None
                elif sec_name == "Metadata":
                    for meta_child in section:
                        mk = _strip_ns(meta_child.tag).strip().lower()
                        mv = (meta_child.text or "").strip()
                        if mk:
                            metadata_items.append((mk, mv))
                elif sec_name == "Tags":
                    tag_items.extend(_extract_tagset(section))
            objects.append(
                ObjectSummary(
                    key=key,
                    etag=etag,
                    last_modified=last_modified,
                    size=size,
                    content_type=content_type,
                    metadata=tuple(metadata_items),
                    tags=tuple(tag_items),
                )
            )
    next_marker = (_child_text(root, "NextMarker") or "").strip() or None
    return ListPage(
        objects=tuple(objects),
        next_token=next_marker,
        is_truncated=next_marker is not None,
    )


def _extract_tagset(element: ET.Element) -> list[tuple[str, str]]:
    """Extract ``(key, value)`` pairs from S3 ``<Tagging>`` or Azure ``<Tags>``."""
    pairs: list[tuple[str, str]] = []
    for node in element.iter():
        if _strip_ns(node.tag) == "Tag":
            key = _child_text(node, "Key")
            value = _child_text(node, "Value") or ""
            if key and key.strip():
                pairs.append((key.strip(), value.strip()))
    return pairs


def _extract_metadata_headers(headers: httpx.Headers) -> tuple[tuple[str, str], ...]:
    """Extract normalized ``x-amz-meta-*`` / ``x-goog-meta-*`` / ``x-ms-meta-*``."""
    items: list[tuple[str, str]] = []
    for raw_key, raw_val in headers.items():
        lower_key = raw_key.lower()
        for prefix in _META_HEADER_PREFIXES:
            if lower_key.startswith(prefix):
                suffix = lower_key[len(prefix) :].strip()
                if suffix:
                    items.append((suffix, raw_val.strip()))
                break
    return tuple(items)


async def list_objects_page(
    http: httpx.AsyncClient,
    *,
    provider: str,
    bucket_base_url: str,
    prefix: str,
    continuation_token: str | None = None,
    max_keys: int = _DEFAULT_PAGE_SIZE,
) -> ListPage:
    """Execute one SSRF-guarded listing page against S3-compatible or Azure Blob."""
    if provider == "azure_blob":
        params: dict[str, str] = {
            "restype": "container",
            "comp": "list",
            "include": "metadata,tags",
            "maxresults": str(max_keys),
        }
        if prefix:
            params["prefix"] = prefix
        if continuation_token:
            params["marker"] = continuation_token
        response = await _guarded_get(http, bucket_base_url, params=params)
        assert response is not None  # allow_404 is False  # noqa: S101
        return _parse_azure_list_xml(response.content)

    params = {
        "list-type": "2",
        "max-keys": str(max_keys),
    }
    if prefix:
        params["prefix"] = prefix
    if continuation_token:
        params["continuation-token"] = continuation_token
    response = await _guarded_get(http, bucket_base_url, params=params)
    assert response is not None  # allow_404 is False  # noqa: S101
    return _parse_s3_list_xml(response.content)


async def list_all_objects(
    http: httpx.AsyncClient,
    *,
    provider: str,
    bucket_base_url: str,
    prefix: str,
    initial_token: str | None = None,
    max_objects: int | None = None,
) -> tuple[list[ObjectSummary], bool]:
    """Paginate all objects under ``prefix``; returns ``(objects, truncated_by_cap)``."""
    collected: list[ObjectSummary] = []
    token = initial_token
    for _ in range(_MAX_PAGINATION_PAGES):
        page = await list_objects_page(
            http,
            provider=provider,
            bucket_base_url=bucket_base_url,
            prefix=prefix,
            continuation_token=token,
        )
        for item in page.objects:
            if max_objects is not None and len(collected) >= max_objects:
                return collected, True
            collected.append(item)
        if not page.is_truncated or not page.next_token:
            return collected, False
        token = page.next_token
    return collected, True


async def probe_bucket(
    http: httpx.AsyncClient,
    *,
    provider: str,
    bucket_base_url: str,
    prefix: str = "",
) -> int:
    """Cheap reachability probe (``max-keys=1``); returns object count in probe."""
    page = await list_objects_page(
        http,
        provider=provider,
        bucket_base_url=bucket_base_url,
        prefix=prefix,
        max_keys=1,
    )
    return len(page.objects)


def _declared_over_cap(response: httpx.Response, max_bytes: int) -> bool:
    raw = response.headers.get("Content-Length")
    if raw is None:
        return False
    try:
        return int(raw) > max_bytes
    except ValueError:
        return False


def _append_capped(buffer: bytearray, chunk: bytes, max_bytes: int) -> bool:
    room = max_bytes + 1 - len(buffer)
    if room > 0:
        buffer.extend(chunk[:room])
    return len(buffer) > max_bytes


async def get_object(
    http: httpx.AsyncClient,
    *,
    bucket_base_url: str,
    key: str,
    max_bytes: int,
) -> DownloadedObject | None:
    """Stream one object under ``max_bytes``; returns ``None`` if over cap or 404."""
    url = build_object_url(bucket_base_url, key)
    pinned, headers, extensions = await _prepare_guarded_target(url)
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            async with http.stream(
                "GET",
                pinned,
                headers=headers,
                extensions=extensions,
                follow_redirects=False,
            ) as response:
                if response.is_redirect:
                    raise ConnectorError(
                        "object storage endpoint attempted an unverified redirect",
                        code="url_blocked",
                    )
                if response.status_code == 429:
                    last_status = 429
                    if attempt < _MAX_ATTEMPTS - 1:
                        await asyncio.sleep(_retry_after_seconds(response))
                    continue
                if response.status_code == 410:
                    raise CursorExpiredError("object storage cursor expired (HTTP 410)")
                if response.status_code == 404:
                    return None
                if response.status_code >= 400:
                    raise ConnectorError(
                        f"object storage api returned {response.status_code}",
                        code="s3_api_error",
                    )
                if _declared_over_cap(response, max_bytes):
                    return None

                buffer = bytearray()
                step = min(_STREAM_CHUNK_BYTES, max_bytes + 1)
                async for chunk in response.aiter_bytes(chunk_size=step):
                    if _append_capped(buffer, chunk, max_bytes):
                        return None

                raw_ct = response.headers.get("Content-Type", "")
                bare_ct = raw_ct.split(";", 1)[0].strip().lower()
                return DownloadedObject(
                    data=bytes(buffer),
                    content_type=bare_ct,
                    etag=_normalize_etag(response.headers.get("ETag")) or None,
                    last_modified=normalize_timestamp(response.headers.get("Last-Modified"))
                    or None,
                    metadata=_extract_metadata_headers(response.headers),
                )
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"s3 storage endpoint unreachable: {type(exc).__name__}",
                code="s3_unreachable",
            ) from exc

    raise ConnectorError(
        f"object storage api returned {last_status}",
        code="s3_rate_limited",
    )


async def get_object_tags(
    http: httpx.AsyncClient,
    *,
    provider: str,
    bucket_base_url: str,
    key: str,
) -> dict[str, str]:
    """Fetch object tags via S3 ``?tagging`` or Azure ``?comp=tags``."""
    url = build_object_url(bucket_base_url, key)
    params = {"comp": "tags"} if provider == "azure_blob" else {"tagging": ""}
    response = await _guarded_get(http, url, params=params, allow_404=True)
    if response is None:
        return {}
    root = _parse_xml_root(response.content)
    return dict(_extract_tagset(root))


__all__ = (
    "DownloadedObject",
    "ListPage",
    "ObjectSummary",
    "build_bucket_base_url",
    "build_object_url",
    "get_object",
    "get_object_tags",
    "list_all_objects",
    "list_objects_page",
    "normalize_timestamp",
    "probe_bucket",
)
