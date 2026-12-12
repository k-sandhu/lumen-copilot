"""Cloud Object Storage connector — S3 / GCS / R2 / MinIO / Azure Blob.

Issue #1161, ADR-0019 §2/§3/§4. The single module boundary that talks to
external cloud object-storage buckets (ADR-0004): plain ``httpx`` S3-compatible
REST (``ListObjectsV2``, ``GetObject``, ``GetObjectTagging``) and Azure Blob
REST over the framework-supplied ``run.http`` client, SSRF-guarded via
:mod:`app.net.egress` — no vendor SDK, no vault/DB/Lumen-storage access from
connector code (ADR-0019 §4 prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``sync(source, run)`` — full read-only prefix enumeration across configured
  prefixes, syncing supported text/Markdown/HTML/PDF/Office objects within
  configured byte caps and capturing an ETag + LastModified baseline cursor;
* ``fetch_changes(source, cursor, run)`` — incremental ETag + LastModified
  change detection yielding atomic :class:`SyncPage` batches with deleted-key
  reconciliation, prefix policy (``.lumen-acl.json``) cascade invalidation
  (``stale_scope_ids`` + budget-bounded descendant re-examination), and
  fail-closed ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed bucket/prefix policy + per-object
  metadata/tag allow-list mapping (:mod:`app.connectors.s3_bucket.acl`).
"""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from types import MappingProxyType
from urllib.parse import urlsplit

import httpx

from app.connectors.base import (
    AclMappingContext,
    ConnectorConfigError,
    ConnectorError,
    ConnectorHealth,
    ConnectorRun,
    CursorExpiredError,
    FetchedDoc,
    FullSyncResult,
    PageIntegrity,
    SourceAcl,
    SyncPage,
)
from app.connectors.s3_bucket import api
from app.connectors.s3_bucket.acl import (
    extract_object_acl_inputs,
    parse_policy_manifest,
)
from app.connectors.s3_bucket.acl import (
    map_acl as _map_acl_impl,
)
from app.core.config import get_settings
from app.core.logging import get_logger
from app.domain.entities import Source
from app.net.egress import EgressBlockedError, check_ip_literal

# Supported cloud object-storage providers.
_SUPPORTED_PROVIDERS = frozenset({"s3", "gcs", "r2", "minio", "azure_blob"})
_ENDPOINT_REQUIRED_PROVIDERS = frozenset({"r2", "minio", "azure_blob"})

# Validation patterns for bucket/container names and region identifiers.
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_REGION_RE = re.compile(r"^[a-z0-9-]{1,64}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

# Whitespace normalization for extracted HTML objects.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Binary document extensions passed straight through to Lumen's parser pipeline.
_BINARY_EXT_TO_MIME = MappingProxyType(
    {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
)

# Text/markup document extensions decoded as UTF-8 readable text.
_TEXT_EXT_TO_MIME = MappingProxyType(
    {
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".markdown": "text/markdown",
        ".csv": "text/plain",
        ".tsv": "text/plain",
        ".json": "text/plain",
        ".yaml": "text/plain",
        ".yml": "text/plain",
        ".xml": "text/plain",
        ".html": "text/plain",
        ".htm": "text/plain",
        ".rst": "text/plain",
        ".log": "text/plain",
    }
)

_HTML_EXTENSIONS = frozenset({".html", ".htm"})

_SUPPORTED_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".docx",
        ".pptx",
        ".xlsx",
        ".txt",
        ".md",
        ".markdown",
        ".csv",
        ".tsv",
        ".json",
        ".yaml",
        ".yml",
        ".xml",
        ".html",
        ".htm",
        ".rst",
        ".log",
    }
)

# Content-Types accepted when an object key carries no file extension.
_BINARY_MIMES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
)
_TEXT_MIMES = frozenset(
    {
        "text/plain",
        "text/markdown",
        "text/csv",
        "text/tab-separated-values",
        "text/html",
        "text/xml",
        "application/json",
        "application/xml",
    }
)

# HTML tags whose inner text is excluded from extracted plain text.
_SKIP_HTML_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_BLOCK_HTML_TAGS = frozenset(
    {
        "p",
        "div",
        "br",
        "li",
        "tr",
        "section",
        "article",
        "blockquote",
        "pre",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
    }
)

# Prefix-scoped ACL policy manifest filename (excluded from content indexing).
_POLICY_MANIFEST_FILENAME = ".lumen-acl.json"
_MAX_POLICY_MANIFEST_BYTES = 1024 * 1024  # 1 MiB

# Bounded ACL/tag fetch retry attempts per object (fail closed on exhaustion).
_ACL_FETCH_ATTEMPTS = 2

# Cascade re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Cursor schema version.
_CURSOR_VERSION = 1

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "provider",
        "bucket",
        "endpoint_url",
        "region",
        "prefixes",
        "path_style",
        "max_object_bytes",
        "fetch_object_tags",
        "include_extensions",
        "acl_policy",
        "collection_id",
    }
)
_ALLOWED_ACL_POLICY_KEYS = frozenset({"grants", "prefix_grants"})


class _AclUnavailable(Exception):
    """Object or prefix ACL data could not be retrieved or parsed (fail closed)."""


@dataclass(frozen=True, slots=True)
class _S3BucketConfig:
    """Validated Cloud Object Storage connector configuration."""

    provider: str
    bucket: str
    endpoint_url: str | None
    region: str
    prefixes: tuple[str, ...]
    path_style: bool
    max_object_bytes: int | None
    fetch_object_tags: bool
    include_extensions: tuple[str, ...] | None
    bucket_grants: tuple[dict[str, object], ...]
    prefix_grants: tuple[tuple[str, tuple[dict[str, object], ...]], ...]


@dataclass(frozen=True, slots=True)
class _DecodedCursor:
    """Parsed incremental cursor carrying prior object and policy snapshots."""

    objects: dict[str, dict[str, str]]
    policies: dict[str, dict[str, str]]
    continuation_token: str | None


class _HtmlTextExtractor(HTMLParser):
    """Call-local HTML-to-text extractor stripping script/style blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _SKIP_HTML_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and lower in _BLOCK_HTML_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _SKIP_HTML_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth == 0 and lower in _BLOCK_HTML_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        raw = "".join(self._parts)
        collapsed = _WS_RUN.sub(" ", raw)
        collapsed = _BLANK_LINES.sub("\n\n", collapsed)
        return "\n".join(line.strip() for line in collapsed.splitlines()).strip()


def extract_html_text(html: str) -> str:
    """Extract clean readable text from an HTML object."""
    if not html:
        return ""
    parser = _HtmlTextExtractor()
    parser.feed(html)
    parser.close()
    return parser.text()


def _validate_endpoint_url(raw: object) -> str:
    """Bounded, DNS-free SSRF + syntax validation for ``endpoint_url``."""
    if not isinstance(raw, str) or not raw.strip():
        raise ConnectorConfigError(
            "endpoint_url must be a non-empty https:// URL",
            code="url_blocked",
        )
    trimmed = raw.strip().rstrip("/")
    parsed = urlsplit(trimmed)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or "@" in parsed.netloc
        or parsed.query
        or parsed.fragment
    ):
        raise ConnectorConfigError(
            "endpoint_url must be a plain https:// URL without userinfo, query, or fragment",
            code="url_blocked",
        )
    try:
        check_ip_literal(parsed.hostname)
    except EgressBlockedError as exc:
        raise ConnectorConfigError(str(exc), code="url_blocked") from exc
    return trimmed


def _validate_prefix(raw: object, *, label: str) -> str:
    if not isinstance(raw, str):
        raise ConnectorConfigError(f"{label} entries must be strings")
    if len(raw) > 512 or _CONTROL_CHARS_RE.search(raw):
        raise ConnectorConfigError(f"{label} entry is too long or contains control characters")
    if raw.startswith("/") or ".." in raw.split("/"):
        raise ConnectorConfigError(f"{label} entry {raw!r} must not start with '/' or contain '..'")
    return raw


def _validate_grant_list(raw: object, *, label: str) -> tuple[dict[str, object], ...]:
    if not isinstance(raw, list):
        raise ConnectorConfigError(f"{label} must be a list of grant objects")
    normalized: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ConnectorConfigError(f"every entry in {label} must be a JSON object")
        if not all(isinstance(k, str) for k in item):
            raise ConnectorConfigError(f"grant keys in {label} must be strings")
        # Ensure strict JSON portability without NaN/infinities/vendor objects.
        try:
            round_tripped = json.loads(json.dumps(item, allow_nan=False))
        except (TypeError, ValueError) as exc:
            raise ConnectorConfigError(f"{label} contains a non-JSON-portable grant value") from exc
        normalized.append(dict(round_tripped))
    return tuple(normalized)


def _parse_acl_policy(
    raw: object,
) -> tuple[tuple[dict[str, object], ...], tuple[tuple[str, tuple[dict[str, object], ...]], ...]]:
    if raw is None:
        return (), ()
    if not isinstance(raw, dict):
        raise ConnectorConfigError("acl_policy must be a JSON object")
    unknown = sorted(set(raw.keys()) - _ALLOWED_ACL_POLICY_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown acl_policy keys: {', '.join(unknown)}")

    grants = _validate_grant_list(raw.get("grants", []), label="acl_policy.grants")
    raw_prefix_grants = raw.get("prefix_grants", {})
    if not isinstance(raw_prefix_grants, dict):
        raise ConnectorConfigError("acl_policy.prefix_grants must be a mapping of prefix to grants")

    prefix_items: list[tuple[str, tuple[dict[str, object], ...]]] = []
    for pfx_key, pfx_val in sorted(raw_prefix_grants.items()):
        valid_pfx = _validate_prefix(pfx_key, label="acl_policy.prefix_grants")
        pfx_grants = _validate_grant_list(pfx_val, label=f"acl_policy.prefix_grants[{valid_pfx!r}]")
        prefix_items.append((valid_pfx, pfx_grants))
    return grants, tuple(prefix_items)


def _parse_config(config: Mapping[str, object]) -> _S3BucketConfig:
    """Validate and parse Cloud Object Storage connector configuration."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown s3_bucket config keys: {', '.join(unknown)}")

    provider_raw = config.get("provider", "s3")
    if not isinstance(provider_raw, str) or provider_raw not in _SUPPORTED_PROVIDERS:
        raise ConnectorConfigError(
            f"provider must be one of: {', '.join(sorted(_SUPPORTED_PROVIDERS))}"
        )

    bucket_raw = config.get("bucket")
    if not isinstance(bucket_raw, str) or not _BUCKET_RE.match(bucket_raw) or ".." in bucket_raw:
        raise ConnectorConfigError(
            "bucket must be a valid 3-63 character lowercase bucket/container name"
        )
    try:
        ipaddress.ip_address(bucket_raw)
    except ValueError:
        pass
    else:
        raise ConnectorConfigError("bucket name must not be formatted as an IP address")

    endpoint_raw = config.get("endpoint_url")
    endpoint_url: str | None = None
    if endpoint_raw is not None:
        endpoint_url = _validate_endpoint_url(endpoint_raw)
    elif provider_raw in _ENDPOINT_REQUIRED_PROVIDERS:
        raise ConnectorConfigError(
            f"endpoint_url is required for provider {provider_raw!r}",
            code="invalid_config",
        )

    region_raw = config.get("region", "us-east-1")
    if not isinstance(region_raw, str) or not _REGION_RE.match(region_raw):
        raise ConnectorConfigError("region must be a lowercase alphanumeric/hyphen identifier")

    prefixes_raw = config.get("prefixes")
    normalized_prefixes: list[str] = []
    if prefixes_raw is None:
        normalized_prefixes = [""]
    else:
        if not isinstance(prefixes_raw, list) or not prefixes_raw:
            raise ConnectorConfigError("prefixes must be a non-empty list of prefix strings")
        seen_prefixes: set[str] = set()
        for entry in prefixes_raw:
            valid_pfx = _validate_prefix(entry, label="prefixes")
            if valid_pfx not in seen_prefixes:
                seen_prefixes.add(valid_pfx)
                normalized_prefixes.append(valid_pfx)

    default_path_style = provider_raw != "s3" or endpoint_url is not None
    path_style_raw = config.get("path_style", default_path_style)
    if not isinstance(path_style_raw, bool):
        raise ConnectorConfigError("path_style must be a boolean")

    max_bytes_raw = config.get("max_object_bytes")
    max_object_bytes: int | None = None
    if max_bytes_raw is not None:
        if (
            isinstance(max_bytes_raw, bool)
            or not isinstance(max_bytes_raw, int)
            or max_bytes_raw < 1
        ):
            raise ConnectorConfigError("max_object_bytes must be a positive integer")
        max_object_bytes = max_bytes_raw

    fetch_tags_raw = config.get("fetch_object_tags", False)
    if not isinstance(fetch_tags_raw, bool):
        raise ConnectorConfigError("fetch_object_tags must be a boolean")

    ext_raw = config.get("include_extensions")
    include_extensions: tuple[str, ...] | None = None
    if ext_raw is not None:
        if not isinstance(ext_raw, list) or not ext_raw:
            raise ConnectorConfigError("include_extensions must be a non-empty list of extensions")
        seen_ext: set[str] = set()
        norm_ext: list[str] = []
        for raw_ext in ext_raw:
            if not isinstance(raw_ext, str):
                raise ConnectorConfigError("each include_extensions entry must be a string")
            ext = raw_ext.strip().lower()
            if not ext.startswith("."):
                ext = f".{ext}"
            if ext not in _SUPPORTED_EXTENSIONS:
                raise ConnectorConfigError(f"unsupported extension {raw_ext!r}")
            if ext not in seen_ext:
                seen_ext.add(ext)
                norm_ext.append(ext)
        include_extensions = tuple(norm_ext)

    bucket_grants, prefix_grants = _parse_acl_policy(config.get("acl_policy"))

    return _S3BucketConfig(
        provider=provider_raw,
        bucket=bucket_raw,
        endpoint_url=endpoint_url,
        region=region_raw,
        prefixes=tuple(normalized_prefixes),
        path_style=path_style_raw,
        max_object_bytes=max_object_bytes,
        fetch_object_tags=fetch_tags_raw,
        include_extensions=include_extensions,
        bucket_grants=bucket_grants,
        prefix_grants=prefix_grants,
    )


def _key_extension(key: str) -> str:
    """Return the lowercased file extension (including ``.``) or ``""``."""
    basename = key.rsplit("/", 1)[-1]
    if "." not in basename or basename.startswith("."):
        return ""
    return "." + basename.rsplit(".", 1)[-1].lower()


def _is_policy_manifest(key: str) -> bool:
    return key.rsplit("/", 1)[-1] == _POLICY_MANIFEST_FILENAME


def _manifest_prefix(key: str) -> str:
    """Return the prefix scope governed by a ``.lumen-acl.json`` manifest key."""
    if "/" not in key:
        return ""
    return key.rsplit("/", 1)[0] + "/"


def _ancestor_prefixes(key: str) -> tuple[str, ...]:
    """Return all directory prefixes enclosing ``key`` from broadest to narrowest."""
    parts = key.split("/")
    prefixes: list[str] = [""]
    current = ""
    for segment in parts[:-1]:
        if not segment:
            continue
        current = f"{current}{segment}/"
        prefixes.append(current)
    return tuple(prefixes)


def _object_scope_ids(bucket: str, key: str) -> frozenset[str]:
    """Container scope chain for ADR-0019 §3 cascade stale-stamping."""
    return frozenset({f"bucket:{bucket}", *(f"prefix:{p}" for p in _ancestor_prefixes(key))})


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _encode_cursor(
    cfg: _S3BucketConfig,
    *,
    objects: Mapping[str, Mapping[str, str]],
    policies: Mapping[str, Mapping[str, str]],
) -> str:
    ordered_objects = {k: dict(objects[k]) for k in sorted(objects)}
    ordered_policies = {k: dict(policies[k]) for k in sorted(policies)}
    return json.dumps(
        {
            "v": _CURSOR_VERSION,
            "provider": cfg.provider,
            "bucket": cfg.bucket,
            "prefixes": list(cfg.prefixes),
            "objects": ordered_objects,
            "policies": ordered_policies,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(cursor: str, *, cfg: _S3BucketConfig) -> _DecodedCursor:
    """Decode and validate an incremental cursor; raises CursorExpiredError on mismatch."""
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("s3_bucket cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("s3_bucket cursor version mismatch")
    if parsed.get("provider") != cfg.provider or parsed.get("bucket") != cfg.bucket:
        raise CursorExpiredError("s3_bucket cursor does not match source provider/bucket")
    raw_prefixes = parsed.get("prefixes")
    if not isinstance(raw_prefixes, list) or list(raw_prefixes) != list(cfg.prefixes):
        raise CursorExpiredError("s3_bucket cursor prefixes do not match current config")

    raw_objects = parsed.get("objects")
    raw_policies = parsed.get("policies", {})
    if not isinstance(raw_objects, dict) or not isinstance(raw_policies, dict):
        raise CursorExpiredError("s3_bucket cursor snapshot maps are malformed")

    objects: dict[str, dict[str, str]] = {}
    for key, meta in raw_objects.items():
        if not isinstance(key, str) or not isinstance(meta, dict):
            raise CursorExpiredError("s3_bucket cursor object snapshot is malformed")
        etag = meta.get("etag")
        last_mod = meta.get("last_modified")
        if not isinstance(etag, str) or not isinstance(last_mod, str):
            raise CursorExpiredError("s3_bucket cursor object entry missing etag/last_modified")
        objects[key] = {"etag": etag, "last_modified": last_mod}

    policies: dict[str, dict[str, str]] = {}
    for pkey, pmeta in raw_policies.items():
        if not isinstance(pkey, str) or not isinstance(pmeta, dict):
            raise CursorExpiredError("s3_bucket cursor policy snapshot is malformed")
        etag = pmeta.get("etag")
        last_mod = pmeta.get("last_modified", "")
        if not isinstance(etag, str) or not isinstance(last_mod, str):
            raise CursorExpiredError("s3_bucket cursor policy entry missing etag")
        policies[pkey] = {"etag": etag, "last_modified": last_mod}

    raw_token = parsed.get("continuation_token")
    continuation_token = raw_token if isinstance(raw_token, str) and raw_token else None
    return _DecodedCursor(
        objects=objects,
        policies=policies,
        continuation_token=continuation_token,
    )


def _resolve_governing_grants(
    key: str,
    *,
    cfg: _S3BucketConfig,
    manifest_policies: Mapping[str, list[dict[str, object]] | None],
) -> tuple[list[dict[str, object]], bool]:
    """Resolve the most-specific bucket/prefix policy grants for ``key``.

    Returns ``(grants, failed)`` where ``failed=True`` indicates a governing
    prefix manifest failed to load or parse (caller must fail closed).
    """
    config_prefix_map = dict(cfg.prefix_grants)
    for prefix in reversed(_ancestor_prefixes(key)):
        if prefix in manifest_policies:
            manifest = manifest_policies[prefix]
            if manifest is None:
                return [], True
            return [dict(g) for g in manifest], False
        if prefix in config_prefix_map:
            return [dict(g) for g in config_prefix_map[prefix]], False
    return [dict(g) for g in cfg.bucket_grants], False


def _extension_allowed(ext: str, *, cfg: _S3BucketConfig) -> bool:
    if cfg.include_extensions is not None:
        return ext in cfg.include_extensions
    if not ext:
        return True  # Extensionless keys are validated against response Content-Type.
    return ext in _SUPPORTED_EXTENSIONS


def _classify_payload(
    *,
    ext: str,
    content_type: str,
    data: bytes,
) -> tuple[str, bytes | None, str] | None:
    """Classify a downloaded object into ``(text, binary_data, mime_type)`` or ``None``."""
    if ext in _BINARY_EXT_TO_MIME:
        return "", data, _BINARY_EXT_TO_MIME[ext]
    if ext in _TEXT_EXT_TO_MIME:
        decoded = data.decode("utf-8", errors="replace")
        if ext in _HTML_EXTENSIONS:
            decoded = extract_html_text(decoded)
        return decoded, None, _TEXT_EXT_TO_MIME[ext]

    # Extensionless object: fall back to declared Content-Type allowlist.
    if content_type in _BINARY_MIMES:
        return "", data, content_type
    if content_type in _TEXT_MIMES:
        decoded = data.decode("utf-8", errors="replace")
        if content_type == "text/html":
            decoded = extract_html_text(decoded)
        return decoded, None, "text/markdown" if content_type == "text/markdown" else "text/plain"
    return None


@dataclass(frozen=True, eq=False, repr=False)
class S3BucketConnector:
    """Read-only Cloud Object Storage connector (Issue #1161, ADR-0019)."""

    name = "s3_bucket"

    # --- config validation ---------------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise bucket/endpoint/prefix/policy config (INV-8)."""
        parsed = _parse_config(config)
        out: dict[str, object] = {
            "provider": parsed.provider,
            "bucket": parsed.bucket,
            "region": parsed.region,
            "prefixes": list(parsed.prefixes),
            "path_style": parsed.path_style,
            "fetch_object_tags": parsed.fetch_object_tags,
        }
        if parsed.endpoint_url is not None:
            out["endpoint_url"] = parsed.endpoint_url
        if parsed.max_object_bytes is not None:
            out["max_object_bytes"] = parsed.max_object_bytes
        if parsed.include_extensions is not None:
            out["include_extensions"] = list(parsed.include_extensions)
        if parsed.bucket_grants or parsed.prefix_grants:
            policy_out: dict[str, object] = {}
            if parsed.bucket_grants:
                policy_out["grants"] = [dict(g) for g in parsed.bucket_grants]
            if parsed.prefix_grants:
                policy_out["prefix_grants"] = {
                    pfx: [dict(g) for g in grants] for pfx, grants in parsed.prefix_grants
                }
            out["acl_policy"] = policy_out
        return out

    # --- ACL capability (pure) -----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed bucket/prefix policy + object allow-list mapper."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap bucket reachability probe (``max-keys=1``); reports faults, never raises."""
        try:
            cfg = _parse_config(source.config)
            base_url = api.build_bucket_base_url(
                provider=cfg.provider,
                bucket=cfg.bucket,
                endpoint_url=cfg.endpoint_url,
                region=cfg.region,
                path_style=cfg.path_style,
            )
            await api.probe_bucket(
                run.http,
                provider=cfg.provider,
                bucket_base_url=base_url,
                prefix=cfg.prefixes[0],
            )
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=f"{cfg.provider}:{cfg.bucket}")

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only enumeration of configured prefixes with byte/type caps."""
        deploy_cap = get_settings().s3_bucket_fetch_max_bytes
        max_objects = get_settings().s3_bucket_max_objects_per_run
        cfg = _parse_config(source.config)
        effective_cap = (
            min(cfg.max_object_bytes, deploy_cap)
            if cfg.max_object_bytes is not None
            else deploy_cap
        )
        base_url = api.build_bucket_base_url(
            provider=cfg.provider,
            bucket=cfg.bucket,
            endpoint_url=cfg.endpoint_url,
            region=cfg.region,
            path_style=cfg.path_style,
        )

        listed_by_key: dict[str, api.ObjectSummary] = {}
        remaining = max_objects
        for prefix in cfg.prefixes:
            if remaining <= 0:
                break
            entries, _ = await api.list_all_objects(
                run.http,
                provider=cfg.provider,
                bucket_base_url=base_url,
                prefix=prefix,
                max_objects=remaining,
            )
            for item in entries:
                if item.key not in listed_by_key:
                    listed_by_key[item.key] = item
                    remaining -= 1
                    if remaining <= 0:
                        break

        # 1. Load prefix ACL manifests first so regular objects inherit them.
        manifest_policies: dict[str, list[dict[str, object]] | None] = {}
        policy_snapshot: dict[str, dict[str, str]] = {}
        for key, item in sorted(listed_by_key.items()):
            if not _is_policy_manifest(key):
                continue
            pfx = _manifest_prefix(key)
            policy_snapshot[key] = {"etag": item.etag, "last_modified": item.last_modified}
            manifest_policies[pfx] = await cls._load_policy_manifest(
                run.http, bucket_base_url=base_url, key=key
            )

        # 2. Fetch and map each regular object within type and size bounds.
        docs: list[FetchedDoc] = []
        object_snapshot: dict[str, dict[str, str]] = {}
        skipped = 0
        for key, item in sorted(listed_by_key.items()):
            if _is_policy_manifest(key) or key.endswith("/"):
                continue
            try:
                doc = await cls._build_object_doc(
                    run.http,
                    item,
                    cfg=cfg,
                    bucket_base_url=base_url,
                    manifest_policies=manifest_policies,
                    ctx=run.acl_context,
                    cap=effective_cap,
                )
            except _AclUnavailable:
                skipped += 1
                continue
            if doc is None:
                skipped += 1
                continue
            docs.append(doc)
            object_snapshot[key] = {"etag": item.etag, "last_modified": item.last_modified}

        baseline_cursor = _encode_cursor(cfg, objects=object_snapshot, policies=policy_snapshot)
        return FullSyncResult(
            docs=tuple(docs),
            baseline_cursor=baseline_cursor,
            skipped_count=skipped,
        )

    # --- incremental sync ----------------------------------------------------

    @classmethod
    async def fetch_changes(
        cls, source: Source, cursor: str, run: ConnectorRun
    ) -> AsyncIterator[SyncPage]:
        """Incremental ETag + LastModified diffing, deletion reconcile, and policy cascades."""
        deploy_cap = get_settings().s3_bucket_fetch_max_bytes
        max_objects = get_settings().s3_bucket_max_objects_per_run
        cfg = _parse_config(source.config)
        effective_cap = (
            min(cfg.max_object_bytes, deploy_cap)
            if cfg.max_object_bytes is not None
            else deploy_cap
        )
        decoded = _decode_cursor(cursor, cfg=cfg)
        base_url = api.build_bucket_base_url(
            provider=cfg.provider,
            bucket=cfg.bucket,
            endpoint_url=cfg.endpoint_url,
            region=cfg.region,
            path_style=cfg.path_style,
        )

        # 1. Enumerate current objects across configured prefixes.
        listed_by_key: dict[str, api.ObjectSummary] = {}
        incomplete = False
        remaining = max_objects
        for idx, prefix in enumerate(cfg.prefixes):
            if remaining <= 0:
                incomplete = True
                break
            entries, truncated = await api.list_all_objects(
                run.http,
                provider=cfg.provider,
                bucket_base_url=base_url,
                prefix=prefix,
                initial_token=decoded.continuation_token if idx == 0 else None,
                max_objects=remaining,
            )
            if truncated:
                incomplete = True
            for item in entries:
                if item.key not in listed_by_key:
                    listed_by_key[item.key] = item
                    remaining -= 1
                    if remaining <= 0:
                        break

        # 2. Detect prefix policy manifest changes (added / modified / deleted).
        current_manifests = {
            key: item for key, item in listed_by_key.items() if _is_policy_manifest(key)
        }
        changed_policy_prefixes: set[str] = set()
        stale_scopes: set[str] = set()
        next_policies: dict[str, dict[str, str]] = {}
        manifest_policies: dict[str, list[dict[str, object]] | None] = {}

        for key, item in sorted(current_manifests.items()):
            pfx = _manifest_prefix(key)
            next_policies[key] = {"etag": item.etag, "last_modified": item.last_modified}
            prev_pol = decoded.policies.get(key)
            if (
                prev_pol is None
                or prev_pol["etag"] != item.etag
                or prev_pol["last_modified"] != item.last_modified
            ):
                changed_policy_prefixes.add(pfx)
                stale_scopes.add(f"prefix:{pfx}")
            loaded = await cls._load_policy_manifest(run.http, bucket_base_url=base_url, key=key)
            manifest_policies[pfx] = loaded
            if loaded is None:
                stale_scopes.add(f"prefix:{pfx}")
                incomplete = True

        for prev_key in decoded.policies:
            if prev_key not in current_manifests:
                pfx = _manifest_prefix(prev_key)
                changed_policy_prefixes.add(pfx)
                stale_scopes.add(f"prefix:{pfx}")

        # 3. Reconcile deleted objects.
        current_regular = {
            key: item
            for key, item in listed_by_key.items()
            if not _is_policy_manifest(key) and not key.endswith("/")
        }
        deleted: set[str] = set()
        for prev_key in decoded.objects:
            if prev_key not in current_regular:
                deleted.add(f"s3:{cfg.bucket}:{prev_key}")

        # 4. Evaluate ETag + LastModified changes on regular objects.
        upserts: list[FetchedDoc] = []
        upserted_keys: set[str] = set()
        next_objects: dict[str, dict[str, str]] = {}

        for key, item in sorted(current_regular.items()):
            ext = _key_extension(key)
            if not _extension_allowed(ext, cfg=cfg) or item.size > effective_cap:
                if key in decoded.objects:
                    deleted.add(f"s3:{cfg.bucket}:{key}")
                continue

            prev = decoded.objects.get(key)
            if (
                prev is not None
                and bool(item.etag or item.last_modified)
                and prev["etag"] == item.etag
                and prev["last_modified"] == item.last_modified
            ):
                next_objects[key] = dict(prev)
                continue

            try:
                doc = await cls._build_object_doc(
                    run.http,
                    item,
                    cfg=cfg,
                    bucket_base_url=base_url,
                    manifest_policies=manifest_policies,
                    ctx=run.acl_context,
                    cap=effective_cap,
                )
            except _AclUnavailable:
                incomplete = True
                continue
            if doc is None:
                if key in decoded.objects:
                    deleted.add(f"s3:{cfg.bucket}:{key}")
                continue
            upserts.append(doc)
            upserted_keys.add(key)
            next_objects[key] = {"etag": item.etag, "last_modified": item.last_modified}

        # 5. Cascade re-examination for changed prefix policy manifests (ADR-0019 §3).
        refetch_budget = _CASCADE_REFETCH_BUDGET
        for pfx in sorted(changed_policy_prefixes):
            try:
                descendants, truncated = await api.list_all_objects(
                    run.http,
                    provider=cfg.provider,
                    bucket_base_url=base_url,
                    prefix=pfx,
                    max_objects=max_objects,
                )
            except ConnectorError:
                stale_scopes.add(f"prefix:{pfx}")
                incomplete = True
                continue
            if truncated:
                incomplete = True
            for desc in descendants:
                if _is_policy_manifest(desc.key) or desc.key.endswith("/"):
                    continue
                if desc.key in upserted_keys:
                    continue
                ext = _key_extension(desc.key)
                if not _extension_allowed(ext, cfg=cfg) or desc.size > effective_cap:
                    continue
                if refetch_budget <= 0:
                    incomplete = True
                    break
                refetch_budget -= 1
                try:
                    doc = await cls._build_object_doc(
                        run.http,
                        desc,
                        cfg=cfg,
                        bucket_base_url=base_url,
                        manifest_policies=manifest_policies,
                        ctx=run.acl_context,
                        cap=effective_cap,
                    )
                except (ConnectorError, _AclUnavailable):
                    incomplete = True
                    continue
                if doc is None:
                    continue
                upserts.append(doc)
                upserted_keys.add(desc.key)
                next_objects[desc.key] = {
                    "etag": desc.etag,
                    "last_modified": desc.last_modified,
                }

        next_cursor = _encode_cursor(cfg, objects=next_objects, policies=next_policies)
        yield SyncPage(
            upserts=tuple(upserts),
            deleted_external_ids=frozenset(deleted),
            next_cursor=next_cursor,
            stale_scope_ids=frozenset(stale_scopes),
            integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
        )

    # --- helpers -------------------------------------------------------------

    @classmethod
    async def _load_policy_manifest(
        cls,
        http: httpx.AsyncClient,
        *,
        bucket_base_url: str,
        key: str,
    ) -> list[dict[str, object]] | None:
        """Download and parse one ``.lumen-acl.json`` manifest; ``None`` fails closed."""
        try:
            downloaded = await api.get_object(
                http,
                bucket_base_url=bucket_base_url,
                key=key,
                max_bytes=_MAX_POLICY_MANIFEST_BYTES,
            )
        except ConnectorError as exc:
            get_logger(__name__).warning(
                "s3_bucket.policy_manifest_fetch_failed",
                key=key,
                code=exc.code,
            )
            return None
        if downloaded is None:
            return None
        parsed = parse_policy_manifest(downloaded.data)
        if parsed is None:
            get_logger(__name__).warning("s3_bucket.policy_manifest_malformed", key=key)
        return parsed

    @classmethod
    async def _fetch_tags_checked(
        cls,
        http: httpx.AsyncClient,
        *,
        provider: str,
        bucket_base_url: str,
        key: str,
    ) -> dict[str, str]:
        """Fetch object tags with bounded retry; raises ``_AclUnavailable`` on fault."""
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                return await api.get_object_tags(
                    http,
                    provider=provider,
                    bucket_base_url=bucket_base_url,
                    key=key,
                )
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "s3_bucket.object_tags_fetch_failed",
                        key=key,
                        code=exc.code,
                    )
                    raise _AclUnavailable(key) from exc
        raise _AclUnavailable(key)  # pragma: no cover — loop always returns or raises

    @classmethod
    async def _build_object_doc(
        cls,
        http: httpx.AsyncClient,
        item: api.ObjectSummary,
        *,
        cfg: _S3BucketConfig,
        bucket_base_url: str,
        manifest_policies: Mapping[str, list[dict[str, object]] | None],
        ctx: AclMappingContext | None,
        cap: int,
    ) -> FetchedDoc | None:
        """Download, classify, and ACL-map one bucket object into a :class:`FetchedDoc`."""
        ext = _key_extension(item.key)
        if not _extension_allowed(ext, cfg=cfg):
            get_logger(__name__).info(
                "s3_bucket.skip_unsupported_object",
                key=item.key,
                extension=ext,
            )
            return None

        if item.size > cap:
            get_logger(__name__).info(
                "s3_bucket.skip_oversize_object",
                key=item.key,
                size=item.size,
            )
            return None

        bucket_grants, policy_failed = _resolve_governing_grants(
            item.key, cfg=cfg, manifest_policies=manifest_policies
        )
        if policy_failed:
            raise _AclUnavailable(item.key)

        downloaded = await api.get_object(
            http,
            bucket_base_url=bucket_base_url,
            key=item.key,
            max_bytes=cap,
        )
        if downloaded is None:
            get_logger(__name__).info("s3_bucket.skip_oversize_or_missing_object", key=item.key)
            return None

        classified = _classify_payload(
            ext=ext,
            content_type=downloaded.content_type or (item.content_type or ""),
            data=downloaded.data,
        )
        if classified is None:
            get_logger(__name__).info(
                "s3_bucket.skip_unsupported_content_type",
                key=item.key,
                content_type=downloaded.content_type,
            )
            return None

        metadata_map: dict[str, str] = dict(item.metadata)
        metadata_map.update(dict(downloaded.metadata))

        tags_map: dict[str, str] = dict(item.tags)
        if cfg.fetch_object_tags and not tags_map:
            fetched_tags = await cls._fetch_tags_checked(
                http,
                provider=cfg.provider,
                bucket_base_url=bucket_base_url,
                key=item.key,
            )
            tags_map.update(fetched_tags)

        obj_acl = extract_object_acl_inputs(metadata_map, tags_map)
        raw_acl: dict[str, object] = {
            "bucket_grants": bucket_grants,
            **obj_acl,
        }
        effective_ctx = (
            ctx
            if ctx is not None
            else AclMappingContext(
                email_to_user_id=MappingProxyType({}),
                evaluated_at=datetime.fromtimestamp(0, tz=UTC),
            )
        )
        principals = cls.map_acl(raw_acl, effective_ctx)
        scope_ids = _object_scope_ids(cfg.bucket, item.key)

        text_body, binary_data, mime_type = classified
        title = item.key.rsplit("/", 1)[-1] or item.key
        modified_at = _parse_iso_utc(downloaded.last_modified or item.last_modified)
        object_url = api.build_object_url(bucket_base_url, item.key)

        return FetchedDoc(
            title=title,
            text=text_body,
            url=object_url,
            external_id=f"s3:{cfg.bucket}:{item.key}",
            modified_at=modified_at,
            acl=SourceAcl(principals=principals, scope_ids=scope_ids),
            data=binary_data,
            mime_type=mime_type,
        )


__all__ = ("S3BucketConnector", "extract_html_text")
