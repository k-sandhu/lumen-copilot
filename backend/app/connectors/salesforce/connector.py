"""The Salesforce connector — read-only SOQL sync, sharing-rule ACL mirroring & incremental sync.

Issue #1152, ADR-0019 §2/§3/§5. The single module boundary that talks to
Salesforce (ADR-0004): plain httpx against Salesforce REST / SOQL / Replication
APIs over the framework's guarded, authenticated ``run.http`` — no vendor SDK,
no vault/DB/config-secret access from connector code (ADR-0019 §4 prohibitions).

Capabilities (auto-discovered off this class, ADR-0019 §4):

* ``oauth_spec()`` — Salesforce OAuth 2.0 endpoints
  (``login.salesforce.com/services/oauth2/authorize``, ``.../token``) + pinned
  host set (``login.salesforce.com`` and optionally the strictly-validated
  configured Salesforce org host from ``SALESFORCE_INSTANCE_HOST``);
* ``fetch_account_email(http)`` — post-exchange identity probe
  (``GET /services/oauth2/userinfo``);
* ``sync(source, run)`` — full read-only SOQL enumeration of configured CRM
  objects (``Account``, ``Opportunity``, ``Case``, ``Contact``, ``Note``,
  ``Knowledge__kav``), capturing the per-object ``SystemModstamp`` baseline
  cursor **before** enumeration begins;
* ``fetch_changes(source, cursor, run)`` — incremental per-object SOQL
  ``SystemModstamp`` replay + Salesforce Replication API ``getDeleted``
  reconciliation yielding atomic :class:`SyncPage` batches, handling Account
  parent-child implicit-sharing cascades (``stale_scope_ids`` + budget-bounded
  descendant re-examination) and fail-closed ``PageIntegrity.INCOMPLETE``;
* ``map_acl(raw, ctx)`` — pure, fail-closed Salesforce owner + ``*Share`` +
  ``UserRecordAccess`` + Public Knowledge Base principal mapping
  (:mod:`app.connectors.salesforce.acl`).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from types import MappingProxyType
from typing import Any
from urllib.parse import quote, urlsplit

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
from app.connectors.oauth import OAuthSpec
from app.connectors.salesforce import api
from app.connectors.salesforce.acl import map_acl as _map_acl_impl
from app.core.logging import get_logger
from app.domain.entities import Source

# Supported Salesforce sObjects in deterministic canonical order.
SUPPORTED_OBJECTS = (
    "Account",
    "Opportunity",
    "Case",
    "Contact",
    "Note",
    "Knowledge__kav",
)

_SUPPORTED_OBJECT_SET = frozenset(
    {
        "Account",
        "Opportunity",
        "Case",
        "Contact",
        "Note",
        "Knowledge__kav",
    }
)

# Strict Salesforce REST API host validation: bare lowercase DNS hostnames
# strictly under ``.salesforce.com`` (e.g. ``acme.my.salesforce.com``,
# ``na139.salesforce.com``, ``acme--uat.sandbox.my.salesforce.com``,
# ``login.salesforce.com``). Never bare ``salesforce.com``, never wildcards.
_SF_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.salesforce\.com$"
)

# Optional Lightning Experience deep-link hostnames (``.lightning.force.com``,
# ``.force.com``, or ``.salesforce.com``).
_SF_LIGHTNING_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.(?:salesforce|force)\.com$"
)

# Strict Salesforce REST API version format (e.g. ``v60.0``).
_API_VERSION_RE = re.compile(r"^v[0-9]{2,3}\.0$")

# Whitespace normalization for extracted rich text fields.
_WS_RUN = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*")

# Tags whose contents are never readable prose in Salesforce rich-text HTML.
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})

_BLOCK_TAGS = frozenset({"p", "div", "br", "section", "article", "blockquote", "pre", "li", "tr"})

# Per-object SOQL field projections (all static, never user-supplied).
_OBJECT_FIELDS = MappingProxyType(
    {
        "Account": (
            "Id, Name, Type, Industry, Website, Phone, BillingCity, BillingState, "
            "BillingCountry, Description, OwnerId, Owner.Email, Owner.IsActive, SystemModstamp"
        ),
        "Opportunity": (
            "Id, Name, StageName, Amount, CloseDate, Probability, Type, NextStep, "
            "Description, AccountId, Account.Name, OwnerId, Owner.Email, Owner.IsActive, "
            "SystemModstamp"
        ),
        "Case": (
            "Id, CaseNumber, Subject, Status, Priority, Origin, Type, Reason, Description, "
            "AccountId, Account.Name, ContactId, OwnerId, Owner.Email, Owner.IsActive, "
            "SystemModstamp"
        ),
        "Contact": (
            "Id, Name, Title, Department, Email, Phone, Description, AccountId, Account.Name, "
            "OwnerId, Owner.Email, Owner.IsActive, SystemModstamp"
        ),
        "Note": (
            "Id, Title, Body, ParentId, IsPrivate, OwnerId, Owner.Email, Owner.IsActive, "
            "SystemModstamp"
        ),
        "Knowledge__kav": (
            "Id, Title, Summary, UrlName, ArticleNumber, PublishStatus, Language, "
            "IsVisibleInApp, IsVisibleInPkb, IsVisibleInCsp, IsVisibleInPrm, "
            "OwnerId, Owner.Email, Owner.IsActive, SystemModstamp"
        ),
    }
)

# Child sObjects affected by Salesforce Account implicit-sharing cascades:
# child sobject -> foreign-key field pointing to Account.Id.
_ACCOUNT_CHILD_FK = MappingProxyType(
    {
        "Opportunity": "AccountId",
        "Case": "AccountId",
        "Contact": "AccountId",
        "Note": "ParentId",
    }
)

# Bounded ACL-fetch retries per batch (ADR-0019 §2 fail closed).
_ACL_FETCH_ATTEMPTS = 2

# Cascade re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200

# Cursor schema version.
_CURSOR_VERSION = 1

# Allowed top-level config keys (collection_id may be attached by framework).
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "instance_url",
        "objects",
        "api_version",
        "lightning_url",
        "collection_id",
    }
)


class _AclUnavailable(Exception):
    """A record batch's sharing/UserRecordAccess rows could not be fetched (fail closed)."""


@dataclass(frozen=True, slots=True)
class _SalesforceConfig:
    """Validated Salesforce source configuration."""

    instance_url: str
    objects: tuple[str, ...]
    api_version: str
    lightning_url: str | None


@dataclass(slots=True)
class _RunCache:
    """Per-run memo of the active Salesforce user directory."""

    users_by_id: dict[str, dict[str, object]] = field(default_factory=dict)


class _RichTextExtractor(HTMLParser):
    """Convert Salesforce rich-text HTML (Knowledge articles, Notes) to clean text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if lower == "li":
            self._parts.append("\n- ")
        elif lower in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if lower in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def _normalize_ws(text: str) -> str:
    collapsed = _WS_RUN.sub(" ", text)
    collapsed = _BLANK_LINES.sub("\n\n", collapsed)
    return "\n".join(line.strip() for line in collapsed.splitlines()).strip()


def extract_rich_text(value: str) -> str:
    """Strip HTML tags from Salesforce rich-text fields into readable plain text."""
    if not value:
        return ""
    if "<" not in value and "&" not in value:
        return _normalize_ws(value)
    parser = _RichTextExtractor()
    parser.feed(value)
    parser.close()
    return _normalize_ws(parser.text())


def _normalize_sf_host(raw: str) -> str | None:
    """Return a bare lowercase ``*.salesforce.com`` hostname, or ``None`` if invalid."""
    candidate = raw.strip().casefold()
    if not candidate or not _SF_HOST_RE.match(candidate):
        return None
    parsed = urlsplit(f"//{candidate}")
    if (
        parsed.hostname != candidate
        or parsed.port is not None
        or "@" in candidate
        or any(ch in candidate for ch in "/:?#*")
    ):
        return None
    return candidate


def _validate_instance_url(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ConnectorConfigError("instance_url must be a non-empty https Salesforce URL")
    trimmed = raw.strip().rstrip("/")
    parsed = urlsplit(trimmed)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.port is not None
        or "@" in parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ConnectorConfigError(
            "instance_url must be a plain https://<org>.salesforce.com origin "
            "without credentials, port, path, or query"
        )
    host = _normalize_sf_host(parsed.hostname)
    if host is None:
        raise ConnectorConfigError(
            f"instance_url host {parsed.hostname!r} must be a valid *.salesforce.com hostname",
            code="url_blocked",
        )
    return f"https://{host}"


def _validate_lightning_url(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ConnectorConfigError("lightning_url must be a non-empty https Salesforce URL")
    trimmed = raw.strip().rstrip("/")
    parsed = urlsplit(trimmed)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.port is not None
        or "@" in parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ConnectorConfigError(
            "lightning_url must be a plain https://<org>.lightning.force.com origin "
            "without credentials, port, path, or query"
        )
    host = parsed.hostname.casefold()
    if not _SF_LIGHTNING_HOST_RE.match(host):
        raise ConnectorConfigError(
            f"lightning_url host {parsed.hostname!r} must be a valid *.salesforce.com "
            "or *.force.com hostname",
            code="url_blocked",
        )
    return f"https://{host}"


def _parse_config(config: Mapping[str, object]) -> _SalesforceConfig:
    """Validate and parse Salesforce connector config; raises ConnectorConfigError."""
    unknown = sorted(set(config.keys()) - _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(f"unknown salesforce config keys: {', '.join(unknown)}")

    instance_url = _validate_instance_url(config.get("instance_url"))

    raw_objects = config.get("objects")
    normalized_objects: tuple[str, ...]
    if raw_objects is None:
        normalized_objects = SUPPORTED_OBJECTS
    else:
        if not isinstance(raw_objects, list) or not raw_objects:
            raise ConnectorConfigError("objects must be a non-empty list of Salesforce sObjects")
        seen: set[str] = set()
        picked: list[str] = []
        for item in raw_objects:
            if not isinstance(item, str):
                raise ConnectorConfigError("each objects entry must be a string")
            name = item.strip()
            if name not in _SUPPORTED_OBJECT_SET:
                raise ConnectorConfigError(f"unsupported salesforce object {item!r}")
            if name not in seen:
                seen.add(name)
                picked.append(name)
        normalized_objects = tuple(picked)

    raw_version = config.get("api_version", api.DEFAULT_API_VERSION)
    if not isinstance(raw_version, str) or not _API_VERSION_RE.match(raw_version.strip()):
        raise ConnectorConfigError("api_version must match vNN.0 (e.g. 'v60.0')")
    api_version = raw_version.strip()

    raw_lightning = config.get("lightning_url")
    lightning_url = _validate_lightning_url(raw_lightning) if raw_lightning is not None else None

    return _SalesforceConfig(
        instance_url=instance_url,
        objects=normalized_objects,
        api_version=api_version,
        lightning_url=lightning_url,
    )


def _format_iso_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    # Salesforce timestamps often arrive as ``2026-07-18T10:05:00.000+0000``.
    normalized = value.strip()
    if normalized.endswith("+0000"):
        normalized = normalized[:-5] + "+00:00"
    elif normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _encode_cursor(object_cursors: Mapping[str, str]) -> str:
    ordered = {key: object_cursors[key] for key in sorted(object_cursors)}
    return json.dumps(
        {"v": _CURSOR_VERSION, "objects": ordered},
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_cursor(cursor: str, *, expected_objects: tuple[str, ...]) -> dict[str, str]:
    """Decode and validate a per-object cursor; raises CursorExpiredError on mismatch."""
    try:
        parsed = json.loads(cursor)
    except ValueError as exc:
        raise CursorExpiredError("salesforce cursor is not valid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("salesforce cursor version mismatch")
    objects = parsed.get("objects")
    if not isinstance(objects, dict):
        raise CursorExpiredError("salesforce cursor missing objects map")

    decoded: dict[str, str] = {}
    for sobject in expected_objects:
        raw_ts = objects.get(sobject)
        if not isinstance(raw_ts, str) or _parse_iso_utc(raw_ts) is None:
            raise CursorExpiredError(
                f"salesforce cursor missing valid timestamp for object {sobject!r}"
            )
        decoded[sobject] = raw_ts
    return decoded


def _lightning_deep_link(cfg: _SalesforceConfig, *, sobject: str, record_id: str) -> str:
    """Construct the canonical Salesforce Lightning Experience record deep link."""
    base = cfg.lightning_url if cfg.lightning_url is not None else cfg.instance_url
    return f"{base}/lightning/r/{quote(sobject, safe='')}/{quote(record_id, safe='')}/view"


def _nested_str(record: Mapping[str, Any], parent_key: str, field_key: str) -> str | None:
    parent = record.get(parent_key)
    if isinstance(parent, Mapping):
        val = parent.get(field_key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _clean_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _render_record(sobject: str, record: Mapping[str, Any], record_id: str) -> tuple[str, str]:
    """Render ``(title, structured_text)`` for one Salesforce record."""
    lines: list[str] = [f"Object: {sobject}", f"Record ID: {record_id}"]

    if sobject == "Account":
        name = _clean_str(record.get("Name")) or record_id
        title = f"Account: {name}"
        for label, key in (
            ("Type", "Type"),
            ("Industry", "Industry"),
            ("Website", "Website"),
            ("Phone", "Phone"),
        ):
            val = _clean_str(record.get(key))
            if val:
                lines.append(f"{label}: {val}")
        location = ", ".join(
            part
            for part in (
                _clean_str(record.get("BillingCity")),
                _clean_str(record.get("BillingState")),
                _clean_str(record.get("BillingCountry")),
            )
            if part
        )
        if location:
            lines.append(f"Location: {location}")
        desc = _clean_str(record.get("Description"))
        if desc:
            lines.append("")
            lines.append(extract_rich_text(desc))
        return title, "\n".join(lines)

    if sobject == "Opportunity":
        name = _clean_str(record.get("Name")) or record_id
        title = f"Opportunity: {name}"
        account_name = _nested_str(record, "Account", "Name")
        if account_name:
            lines.append(f"Account: {account_name}")
        for label, key in (
            ("Stage", "StageName"),
            ("Close Date", "CloseDate"),
            ("Type", "Type"),
            ("Next Step", "NextStep"),
        ):
            val = _clean_str(record.get(key))
            if val:
                lines.append(f"{label}: {val}")
        amount = record.get("Amount")
        if isinstance(amount, int | float) and not isinstance(amount, bool):
            lines.append(f"Amount: {amount}")
        probability = record.get("Probability")
        if isinstance(probability, int | float) and not isinstance(probability, bool):
            lines.append(f"Probability: {probability}%")
        desc = _clean_str(record.get("Description"))
        if desc:
            lines.append("")
            lines.append(extract_rich_text(desc))
        return title, "\n".join(lines)

    if sobject == "Case":
        case_num = _clean_str(record.get("CaseNumber"))
        subject = _clean_str(record.get("Subject")) or record_id
        title = f"Case #{case_num}: {subject}" if case_num else f"Case: {subject}"
        account_name = _nested_str(record, "Account", "Name")
        if account_name:
            lines.append(f"Account: {account_name}")
        for label, key in (
            ("Case Number", "CaseNumber"),
            ("Status", "Status"),
            ("Priority", "Priority"),
            ("Origin", "Origin"),
            ("Type", "Type"),
            ("Reason", "Reason"),
        ):
            val = _clean_str(record.get(key))
            if val:
                lines.append(f"{label}: {val}")
        desc = _clean_str(record.get("Description"))
        if desc:
            lines.append("")
            lines.append(extract_rich_text(desc))
        return title, "\n".join(lines)

    if sobject == "Contact":
        name = _clean_str(record.get("Name")) or record_id
        title = f"Contact: {name}"
        account_name = _nested_str(record, "Account", "Name")
        if account_name:
            lines.append(f"Account: {account_name}")
        for label, key in (
            ("Title", "Title"),
            ("Department", "Department"),
            ("Email", "Email"),
            ("Phone", "Phone"),
        ):
            val = _clean_str(record.get(key))
            if val:
                lines.append(f"{label}: {val}")
        desc = _clean_str(record.get("Description"))
        if desc:
            lines.append("")
            lines.append(extract_rich_text(desc))
        return title, "\n".join(lines)

    if sobject == "Note":
        raw_title = _clean_str(record.get("Title")) or record_id
        title = f"Note: {raw_title}"
        parent_id = _clean_str(record.get("ParentId"))
        if parent_id:
            lines.append(f"Parent ID: {parent_id}")
        if record.get("IsPrivate") is True:
            lines.append("Visibility: Private")
        body = _clean_str(record.get("Body"))
        if body:
            lines.append("")
            lines.append(extract_rich_text(body))
        return title, "\n".join(lines)

    # Knowledge__kav
    raw_title = _clean_str(record.get("Title")) or record_id
    article_num = _clean_str(record.get("ArticleNumber"))
    title = f"Knowledge #{article_num}: {raw_title}" if article_num else f"Knowledge: {raw_title}"
    for label, key in (
        ("Article Number", "ArticleNumber"),
        ("URL Name", "UrlName"),
        ("Publish Status", "PublishStatus"),
        ("Language", "Language"),
    ):
        val = _clean_str(record.get(key))
        if val:
            lines.append(f"{label}: {val}")
    summary = _clean_str(record.get("Summary"))
    if summary:
        lines.append("")
        lines.append(extract_rich_text(summary))
    return title, "\n".join(lines)


def _record_scope_ids(sobject: str, record: Mapping[str, Any]) -> frozenset[str]:
    """Container scope chain for ADR-0019 §3 cascade invalidation."""
    scopes: set[str] = {f"object:{sobject}"}
    account_id = _clean_str(record.get("AccountId"))
    if account_id:
        scopes.add(f"account:{account_id}")
    if sobject == "Note":
        parent_id = _clean_str(record.get("ParentId"))
        if parent_id:
            scopes.add(f"parent:{parent_id}")
            if parent_id.startswith("001"):
                scopes.add(f"account:{parent_id}")
    return frozenset(scopes)


def _is_unprovable_live_record(sobject: str, record: Mapping[str, Any]) -> bool:
    """True when a live incremental record carries no interpretable metadata."""
    has_timestamp = _parse_iso_utc(record.get("SystemModstamp")) is not None
    has_owner = isinstance(record.get("OwnerId"), str) and bool(record.get("OwnerId"))
    title_keys = ("Name", "Title", "Subject", "CaseNumber")
    has_title = any(isinstance(record.get(k), str) and bool(record.get(k)) for k in title_keys)
    return not has_timestamp and not has_owner and not has_title


def _build_full_soql(sobject: str) -> str:
    fields = _OBJECT_FIELDS[sobject]
    if sobject == "Knowledge__kav":
        return f"SELECT {fields} FROM Knowledge__kav WHERE PublishStatus = 'Online'"
    return f"SELECT {fields} FROM {sobject}"


def _build_incremental_soql(sobject: str, *, since_iso: str) -> str:
    fields = _OBJECT_FIELDS[sobject]
    if sobject == "Knowledge__kav":
        return (
            f"SELECT {fields} FROM Knowledge__kav "
            f"WHERE PublishStatus IN ('Online', 'Archived') "
            f"AND SystemModstamp >= {since_iso} ORDER BY SystemModstamp ASC"
        )
    return (
        f"SELECT {fields} FROM {sobject} "
        f"WHERE SystemModstamp >= {since_iso} ORDER BY SystemModstamp ASC"
    )


def _build_account_children_soql(child_sobject: str, *, account_id: str) -> str:
    fields = _OBJECT_FIELDS[child_sobject]
    fk = _ACCOUNT_CHILD_FK[child_sobject]
    return f"SELECT {fields} FROM {child_sobject} WHERE {fk} = '{account_id}'"


@dataclass(frozen=True, eq=False, repr=False)
class SalesforceConnector:
    """Managed read-only Salesforce connector (ADR-0019, Issue #1152)."""

    name = "salesforce"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalise Salesforce source config (INV-8)."""
        parsed = _parse_config(config)
        out: dict[str, object] = {
            "instance_url": parsed.instance_url,
            "objects": list(parsed.objects),
            "api_version": parsed.api_version,
        }
        if parsed.lightning_url is not None:
            out["lightning_url"] = parsed.lightning_url
        return out

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Salesforce OAuth 2.0 endpoints + pinned host set (ADR-0019 §4/§5)."""
        from app.core.config import get_settings

        client_id = get_settings().salesforce_oauth_client_id
        client_secret = get_settings().salesforce_oauth_client_secret
        configured_host = get_settings().salesforce_instance_host

        normalized_host = _normalize_sf_host(configured_host) if configured_host else None
        if normalized_host is not None and normalized_host != "login.salesforce.com":
            allowed_hosts: tuple[str, ...] = ("login.salesforce.com", normalized_host)
        else:
            allowed_hosts = ("login.salesforce.com",)

        return OAuthSpec(
            authorize_url="https://login.salesforce.com/services/oauth2/authorize",
            token_url="https://login.salesforce.com/services/oauth2/token",
            scopes=("api", "refresh_token", "openid", "email"),
            client_id=client_id,
            client_secret=client_secret,
            allowed_hosts=allowed_hosts,
            extra_authorize_params={"prompt": "consent"},
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange Salesforce identity probe (``GET /services/oauth2/userinfo``)."""
        return await api.fetch_userinfo_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed Salesforce owner + share/UserRecordAccess ACL mapping."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Cheap token-validity probe (``userinfo``); reports faults, never raises."""
        try:
            email = await api.fetch_userinfo_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe reports fault as health result
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- full sync -----------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full read-only SOQL enumeration of configured sObjects (ADR-0019 §3 bootstrap).

        Captures the per-object ``SystemModstamp`` baseline cursor **before**
        enumeration begins so the first incremental replay covers the
        enumeration window.
        """
        from app.core.config import get_settings

        cap = get_settings().salesforce_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = run.acl_context

        # 1. Capture baseline timestamp BEFORE enumeration begins.
        baseline_ts = _format_iso_utc(datetime.now(UTC))
        baseline_cursor = _encode_cursor({obj: baseline_ts for obj in cfg.objects})

        # 2. Fetch active user directory once per run for share-row resolution.
        users_by_id = await api.fetch_active_users(
            run.http, instance_url=cfg.instance_url, api_version=cfg.api_version
        )
        cache = _RunCache(users_by_id=users_by_id)

        docs: list[FetchedDoc] = []
        skipped = 0

        # 3. Enumerate each configured sObject.
        for sobject in cfg.objects:
            records = await api.soql_query_all(
                run.http,
                instance_url=cfg.instance_url,
                api_version=cfg.api_version,
                soql=_build_full_soql(sobject),
            )
            batch_docs, batch_skipped = await cls._build_record_docs(
                run.http,
                records,
                sobject=sobject,
                cfg=cfg,
                ctx=ctx,
                cap=cap,
                cache=cache,
                fail_batch_as_skip=True,
            )
            docs.extend(batch_docs)
            skipped += batch_skipped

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
        """Incremental SOQL ``SystemModstamp`` + ``getDeleted`` replay (ADR-0019 §3).

        Yields one :class:`SyncPage` per SOQL result page so the framework can
        commit mutations, ``stale_scope_ids`` stamps, and ``next_cursor``
        atomically. Handles:

        * ``getDeleted`` records & archived ``Knowledge__kav`` → ``deleted_external_ids``;
        * changed ``Account`` records → ``stale_scope_ids`` (``account:<id>``) +
          budget-bounded child record (Opportunity/Case/Contact/Note) re-examination;
        * missing metadata, child enumeration failure, budget exhaustion, or
          failed share/URA fetches → ``PageIntegrity.INCOMPLETE`` (fail closed);
        * invalid/malformed/HTTP-410/``INVALID_REPLICATION_DATE`` cursor →
          :class:`CursorExpiredError` before any page is yielded.
        """
        from app.core.config import get_settings

        cap = get_settings().salesforce_fetch_max_bytes
        cfg = _parse_config(source.config)
        ctx = run.acl_context
        object_cursors = _decode_cursor(cursor, expected_objects=cfg.objects)
        now_iso = _format_iso_utc(datetime.now(UTC))

        # Pre-flight: validate cursors against getDeleted for every configured
        # object BEFORE yielding any page so an expired cursor raises
        # CursorExpiredError cleanly before any partial commit (ADR-0019 §3).
        prefetched_deletes: dict[str, frozenset[str]] = {}
        for sobject in cfg.objects:
            since_iso = object_cursors[sobject]
            if since_iso < now_iso:
                prefetched_deletes[sobject] = await api.get_deleted_ids(
                    run.http,
                    instance_url=cfg.instance_url,
                    api_version=cfg.api_version,
                    sobject=sobject,
                    start_iso=since_iso,
                    end_iso=now_iso,
                )
            else:
                prefetched_deletes[sobject] = frozenset()

        users_by_id = await api.fetch_active_users(
            run.http, instance_url=cfg.instance_url, api_version=cfg.api_version
        )
        cache = _RunCache(users_by_id=users_by_id)
        refetch_budget = _CASCADE_REFETCH_BUDGET

        for sobject in cfg.objects:
            since_iso = object_cursors[sobject]
            soql = _build_incremental_soql(sobject, since_iso=since_iso)
            high_water = since_iso
            next_url: str | None = None
            pending_deleted = set(prefetched_deletes.get(sobject, frozenset()))

            for page_idx in range(api._MAX_PAGINATION_PAGES):
                payload = await api.soql_query_page(
                    run.http,
                    instance_url=cfg.instance_url,
                    api_version=cfg.api_version,
                    soql=soql if page_idx == 0 else None,
                    next_records_url=next_url,
                )
                raw_records = payload.get("records")
                records = raw_records if isinstance(raw_records, list) else []

                upserts: list[FetchedDoc] = []
                upserted_ids: set[str] = set()
                deleted: set[str] = set()
                stale_scopes: set[str] = set()
                live_records: list[dict[str, Any]] = []
                changed_account_ids: list[str] = []
                incomplete = False

                if page_idx == 0 and pending_deleted:
                    for del_id in pending_deleted:
                        deleted.add(f"{sobject}:{del_id}")
                        if sobject == "Account":
                            stale_scopes.add(f"account:{del_id}")

                for item in records:
                    if not isinstance(item, dict):
                        incomplete = True
                        continue
                    rec_id = item.get("Id")
                    if not isinstance(rec_id, str) or not api.SF_ID_RE.match(rec_id):
                        incomplete = True
                        continue

                    mod_dt = _parse_iso_utc(item.get("SystemModstamp"))
                    if mod_dt is not None:
                        mod_iso = _format_iso_utc(mod_dt)
                        if mod_iso > high_water:
                            high_water = mod_iso

                    is_deleted = item.get("IsDeleted") is True or (
                        sobject == "Knowledge__kav" and item.get("PublishStatus") == "Archived"
                    )
                    if is_deleted:
                        deleted.add(f"{sobject}:{rec_id}")
                        if sobject == "Account":
                            stale_scopes.add(f"account:{rec_id}")
                        continue

                    if _is_unprovable_live_record(sobject, item):
                        incomplete = True
                        continue

                    live_records.append(item)
                    if sobject == "Account":
                        changed_account_ids.append(rec_id)

                if live_records:
                    try:
                        batch_docs, _ = await cls._build_record_docs(
                            run.http,
                            live_records,
                            sobject=sobject,
                            cfg=cfg,
                            ctx=ctx,
                            cap=cap,
                            cache=cache,
                            fail_batch_as_skip=False,
                        )
                    except _AclUnavailable:
                        incomplete = True
                    else:
                        for doc in batch_docs:
                            if doc.external_id is not None:
                                upserted_ids.add(doc.external_id)
                            upserts.append(doc)

                # Account implicit-sharing cascade: Salesforce does not bump
                # SystemModstamp on child Opportunities/Cases/Contacts/Notes
                # when Account ownership or AccountShare rules change.
                if changed_account_ids:
                    (
                        cascade_docs,
                        used,
                        cascade_ok,
                        cascade_scopes,
                    ) = await cls._cascade_account_children(
                        run.http,
                        changed_account_ids,
                        cfg=cfg,
                        ctx=ctx,
                        cap=cap,
                        cache=cache,
                        already_emitted=upserted_ids,
                        budget=refetch_budget,
                    )
                    refetch_budget -= used
                    stale_scopes |= cascade_scopes
                    upserts.extend(cascade_docs)
                    if not cascade_ok:
                        incomplete = True

                object_cursors[sobject] = high_water
                next_cursor = _encode_cursor(object_cursors)
                yield SyncPage(
                    upserts=tuple(upserts),
                    deleted_external_ids=frozenset(deleted),
                    next_cursor=next_cursor,
                    stale_scope_ids=frozenset(stale_scopes),
                    integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
                )

                done = payload.get("done", True)
                raw_next = payload.get("nextRecordsUrl")
                if done is True or not isinstance(raw_next, str) or not raw_next:
                    break
                next_url = raw_next
            else:
                raise ConnectorError(
                    "salesforce soql pagination exceeded safety limit",
                    code="salesforce_api_error",
                )

    # --- helpers -------------------------------------------------------------

    @classmethod
    async def _fetch_batch_acls(
        cls,
        http: httpx.AsyncClient,
        *,
        cfg: _SalesforceConfig,
        sobject: str,
        record_ids: Sequence[str],
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
        """Fetch share / UserRecordAccess rows for ``record_ids`` with bounded retry."""
        if not record_ids:
            return {}, {}

        share_map: dict[str, list[dict[str, Any]]] = {}
        ura_map: dict[str, list[dict[str, Any]]] = {}

        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                if sobject in api.SHARE_TABLE_SPEC:
                    share_map = await api.fetch_share_rows(
                        http,
                        instance_url=cfg.instance_url,
                        api_version=cfg.api_version,
                        sobject=sobject,
                        record_ids=record_ids,
                    )
                else:
                    ura_map = await api.fetch_user_record_access(
                        http,
                        instance_url=cfg.instance_url,
                        api_version=cfg.api_version,
                        record_ids=record_ids,
                    )
                return share_map, ura_map
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "salesforce.acl_fetch_failed",
                        sobject=sobject,
                        count=len(record_ids),
                        code=exc.code,
                    )
                    raise _AclUnavailable(sobject) from exc
        raise _AclUnavailable(sobject)  # pragma: no cover — loop always returns or raises

    @classmethod
    async def _build_record_docs(
        cls,
        http: httpx.AsyncClient,
        records: Sequence[Mapping[str, Any]],
        *,
        sobject: str,
        cfg: _SalesforceConfig,
        ctx: AclMappingContext | None,
        cap: int,
        cache: _RunCache,
        fail_batch_as_skip: bool,
    ) -> tuple[list[FetchedDoc], int]:
        """Build :class:`FetchedDoc` instances with mirrored ACLs for a record batch."""
        valid_records: list[tuple[str, Mapping[str, Any]]] = []
        skipped = 0
        for rec in records:
            rec_id = rec.get("Id")
            if not isinstance(rec_id, str) or not api.SF_ID_RE.match(rec_id):
                skipped += 1
                continue
            valid_records.append((rec_id, rec))

        if not valid_records:
            return [], skipped

        record_ids = [rec_id for rec_id, _ in valid_records]
        try:
            share_map, ura_map = await cls._fetch_batch_acls(
                http, cfg=cfg, sobject=sobject, record_ids=record_ids
            )
        except _AclUnavailable:
            if fail_batch_as_skip:
                return [], skipped + len(valid_records)
            raise

        effective_ctx = (
            ctx
            if ctx is not None
            else AclMappingContext(
                email_to_user_id=MappingProxyType({}),
                evaluated_at=datetime.fromtimestamp(0, tz=UTC),
            )
        )

        docs: list[FetchedDoc] = []
        for rec_id, rec in valid_records:
            title, text = _render_record(sobject, rec, rec_id)
            if len(text.encode("utf-8")) > cap:
                get_logger(__name__).info(
                    "salesforce.skip_oversize_record",
                    sobject=sobject,
                    record_id=rec_id,
                )
                skipped += 1
                continue

            raw_acl = api.normalize_record_acl(
                rec,
                sobject=sobject,
                share_rows=share_map.get(rec_id, ()),
                user_record_access_rows=ura_map.get(rec_id, ()),
                users_by_id=cache.users_by_id,
            )
            principals = cls.map_acl(raw_acl, effective_ctx)
            scope_ids = _record_scope_ids(sobject, rec)

            docs.append(
                FetchedDoc(
                    title=title,
                    text=text,
                    url=_lightning_deep_link(cfg, sobject=sobject, record_id=rec_id),
                    external_id=f"{sobject}:{rec_id}",
                    modified_at=_parse_iso_utc(rec.get("SystemModstamp")),
                    acl=SourceAcl(principals=principals, scope_ids=scope_ids),
                    mime_type="text/plain",
                )
            )

        return docs, skipped

    @classmethod
    async def _cascade_account_children(
        cls,
        http: httpx.AsyncClient,
        account_ids: Sequence[str],
        *,
        cfg: _SalesforceConfig,
        ctx: AclMappingContext | None,
        cap: int,
        cache: _RunCache,
        already_emitted: set[str],
        budget: int,
    ) -> tuple[list[FetchedDoc], int, bool, set[str]]:
        """Re-examine child records of changed Accounts under a per-run budget."""
        child_objects = tuple(obj for obj in cfg.objects if obj in _ACCOUNT_CHILD_FK)
        stale_scopes: set[str] = {f"account:{acc_id}" for acc_id in account_ids}
        if not child_objects:
            return [], 0, True, stale_scopes

        collected: dict[str, list[dict[str, Any]]] = {}
        seen_ext_ids: set[str] = set()
        complete = True

        for acc_id in account_ids:
            for child_obj in child_objects:
                soql = _build_account_children_soql(child_obj, account_id=acc_id)
                try:
                    rows = await api.soql_query_all(
                        http,
                        instance_url=cfg.instance_url,
                        api_version=cfg.api_version,
                        soql=soql,
                    )
                except ConnectorError:
                    complete = False
                    continue
                for row in rows:
                    rec_id = row.get("Id")
                    if not isinstance(rec_id, str) or not api.SF_ID_RE.match(rec_id):
                        continue
                    ext_id = f"{child_obj}:{rec_id}"
                    if ext_id in already_emitted or ext_id in seen_ext_ids:
                        continue
                    seen_ext_ids.add(ext_id)
                    collected.setdefault(child_obj, []).append(row)

        docs: list[FetchedDoc] = []
        used = 0
        for child_obj, rows in collected.items():
            remaining = budget - used
            if remaining <= 0:
                complete = False
                break
            if len(rows) > remaining:
                complete = False
                to_process = rows[:remaining]
            else:
                to_process = rows
            used += len(to_process)
            try:
                child_docs, _ = await cls._build_record_docs(
                    http,
                    to_process,
                    sobject=child_obj,
                    cfg=cfg,
                    ctx=ctx,
                    cap=cap,
                    cache=cache,
                    fail_batch_as_skip=False,
                )
            except _AclUnavailable:
                complete = False
                continue
            for doc in child_docs:
                if doc.external_id is not None:
                    already_emitted.add(doc.external_id)
                docs.append(doc)

        return docs, used, complete, stale_scopes


__all__ = ("SUPPORTED_OBJECTS", "SalesforceConnector", "extract_rich_text")
