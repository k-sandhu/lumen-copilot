"""Thin Salesforce REST / SOQL helpers — plain httpx, no vendor SDK (ADR-0019 §4/§5).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to the connector's fixed allowlist) and
returns plain dict/list projections of Salesforce's versioned REST responses;
nothing vendor-typed escapes to callers (ADR-0004).

Endpoints:

* ``GET https://login.salesforce.com/services/oauth2/userinfo`` — post-exchange
  identity & health probe;
* ``GET {instance_url}/services/data/{api_version}/query`` (and relative
  ``nextRecordsUrl`` continuation paths) — SOQL record enumeration, incremental
  ``SystemModstamp`` replay, active ``User`` directory, ``*Share`` rows, and
  ``UserRecordAccess`` evaluations;
* ``GET {instance_url}/services/data/{api_version}/sobjects/{sobject}/deleted/``
  — Salesforce Replication API ``getDeleted`` reconciliation.

No arbitrary external URL is ever dialled: ``instance_url`` is validated to a
strict ``https://<host>.salesforce.com`` origin, ``api_version`` matches
``vNN.0``, Salesforce IDs are validated against ``^[A-Za-z0-9]{15,18}$`` before
SOQL interpolation, and ``nextRecordsUrl`` must stay a relative
``/services/data/`` path.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import ConnectorError, CursorExpiredError

# Pinned Salesforce OAuth login host for userinfo identity probe.
LOGIN_HOST_BASE = "https://login.salesforce.com"

# Default Salesforce REST API version.
DEFAULT_API_VERSION = "v60.0"

# Bounded 429 handling: attempts and ceiling on a server-suggested wait.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Upper bound on paginated pages per single SOQL query (defensive guard against
# a misbehaving server looping pagination forever).
_MAX_PAGINATION_PAGES = 200

# Batch size for IN (...) SOQL clauses over validated Salesforce IDs.
_ID_BATCH_SIZE = 100

# Strict Salesforce 15- or 18-character alphanumeric record identifier.
SF_ID_RE = re.compile(r"^[A-Za-z0-9]{15,18}$")

# Salesforce error codes signaling an expired/out-of-window cursor or locator.
_CURSOR_EXPIRED_ERROR_CODES = frozenset(
    {"INVALID_REPLICATION_DATE", "START_DATE_OUT_OF_RANGE", "INVALID_QUERY_LOCATOR"}
)

# Salesforce error codes signaling an sObject does not support getDeleted.
_NOT_REPLICABLE_ERROR_CODES = frozenset({"NOT_REPLICABLE", "INVALID_TYPE"})

# Share-table metadata for standard CRM objects supporting *Share tables:
# sobject -> (share_sobject, parent_fk_field, access_level_field).
SHARE_TABLE_SPEC = MappingProxyType(
    {
        "Account": ("AccountShare", "AccountId", "AccountAccessLevel"),
        "Opportunity": ("OpportunityShare", "OpportunityId", "OpportunityAccessLevel"),
        "Case": ("CaseShare", "CaseId", "CaseAccessLevel"),
        "Contact": ("ContactShare", "ContactId", "ContactAccessLevel"),
    }
)

# RowCauses that represent direct (non-inherited) sharing grants on a record.
_DIRECT_ROW_CAUSES = frozenset({"Owner", "Manual", "Team", "UserRecordAccess"})


def _retry_after_seconds(response: httpx.Response) -> float:
    raw = response.headers.get("Retry-After", "1")
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 1.0
    return max(0.0, min(seconds, _MAX_RETRY_AFTER_SECONDS))


def _extract_sf_error_codes(response: httpx.Response) -> frozenset[str]:
    """Extract Salesforce ``errorCode`` strings from a JSON error array/object."""
    try:
        body = response.json()
    except ValueError:
        return frozenset()
    codes: set[str] = set()
    if isinstance(body, list):
        for item in body:
            if isinstance(item, Mapping):
                code = item.get("errorCode")
                if isinstance(code, str) and code:
                    codes.add(code)
    elif isinstance(body, Mapping):
        code = body.get("errorCode")
        if isinstance(code, str) and code:
            codes.add(code)
    return frozenset(codes)


async def _request(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    allow_not_replicable: bool = False,
) -> httpx.Response:
    """One guarded GET with bounded 429 backoff; typed errors, never vendor ones."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(url, params=params)
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"salesforce api unreachable: {type(exc).__name__}",
                code="salesforce_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("salesforce sync cursor expired (HTTP 410)")
        if response.status_code >= 400:
            sf_codes = _extract_sf_error_codes(response)
            if sf_codes & _CURSOR_EXPIRED_ERROR_CODES:
                raise CursorExpiredError(
                    "salesforce sync cursor expired or outside replication window"
                )
            if allow_not_replicable and (sf_codes & _NOT_REPLICABLE_ERROR_CODES):
                return response
            raise ConnectorError(
                f"salesforce api returned {response.status_code}",
                code="salesforce_api_error",
            )
        return response
    raise ConnectorError(
        f"salesforce api returned {last_status}",
        code="salesforce_rate_limited",
    )


async def _request_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    response = await _request(http, url, params=params)
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "salesforce api returned a non-JSON body",
            code="salesforce_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "salesforce api returned an unexpected shape",
            code="salesforce_api_error",
        )
    return payload


def _validate_sf_id(record_id: str) -> str:
    if not SF_ID_RE.match(record_id):
        raise ConnectorError(
            f"invalid salesforce record id {record_id!r}",
            code="salesforce_api_error",
        )
    return record_id


def _validate_next_records_url(next_url: str) -> str:
    """Ensure ``nextRecordsUrl`` stays a relative Salesforce REST path."""
    if (
        not next_url.startswith("/services/data/")
        or "://" in next_url
        or ".." in next_url
        or "@" in next_url
        or next_url.startswith("//")
    ):
        raise ConnectorError(
            "salesforce api returned an unsafe nextRecordsUrl",
            code="salesforce_api_error",
        )
    return next_url


def _data_base(instance_url: str, api_version: str) -> str:
    return f"{instance_url}/services/data/{quote(api_version, safe='.')}"


async def fetch_userinfo_email(http: httpx.AsyncClient) -> str | None:
    """Authenticated Salesforce account email via OAuth2 ``userinfo``, or ``None``."""
    payload = await _request_json(http, f"{LOGIN_HOST_BASE}/services/oauth2/userinfo")
    email = payload.get("email")
    return email if isinstance(email, str) and email else None


async def soql_query_page(
    http: httpx.AsyncClient,
    *,
    instance_url: str,
    api_version: str,
    soql: str | None = None,
    next_records_url: str | None = None,
) -> dict[str, Any]:
    """Execute one page of a SOQL query (initial or ``nextRecordsUrl``)."""
    if next_records_url is not None:
        safe_path = _validate_next_records_url(next_records_url)
        return await _request_json(http, f"{instance_url}{safe_path}")
    if not soql:
        raise ConnectorError("soql query must be non-empty", code="salesforce_api_error")
    return await _request_json(
        http,
        f"{_data_base(instance_url, api_version)}/query",
        params={"q": soql},
    )


async def soql_query_all(
    http: httpx.AsyncClient,
    *,
    instance_url: str,
    api_version: str,
    soql: str,
) -> list[dict[str, Any]]:
    """Collect all ``records`` across a paginated SOQL query."""
    records: list[dict[str, Any]] = []
    next_url: str | None = None
    for page_idx in range(_MAX_PAGINATION_PAGES):
        payload = await soql_query_page(
            http,
            instance_url=instance_url,
            api_version=api_version,
            soql=soql if page_idx == 0 else None,
            next_records_url=next_url,
        )
        batch = payload.get("records")
        if isinstance(batch, list):
            records.extend(entry for entry in batch if isinstance(entry, dict))
        done = payload.get("done", True)
        raw_next = payload.get("nextRecordsUrl")
        if done is True or not isinstance(raw_next, str) or not raw_next:
            return records
        next_url = raw_next
    raise ConnectorError(
        "salesforce soql pagination exceeded safety limit",
        code="salesforce_api_error",
    )


async def fetch_active_users(
    http: httpx.AsyncClient,
    *,
    instance_url: str,
    api_version: str,
) -> dict[str, dict[str, object]]:
    """Fetch active Salesforce users keyed by UserId for share-row resolution."""
    soql = "SELECT Id, Email, IsActive FROM User WHERE IsActive = true AND Email != null"
    rows = await soql_query_all(http, instance_url=instance_url, api_version=api_version, soql=soql)
    users: dict[str, dict[str, object]] = {}
    for row in rows:
        uid = row.get("Id")
        email = row.get("Email")
        is_active = row.get("IsActive")
        if (
            isinstance(uid, str)
            and SF_ID_RE.match(uid)
            and isinstance(email, str)
            and email
            and is_active is True
        ):
            users[uid] = {"email": email, "active": True}
    return users


async def fetch_share_rows(
    http: httpx.AsyncClient,
    *,
    instance_url: str,
    api_version: str,
    sobject: str,
    record_ids: Sequence[str],
) -> dict[str, list[dict[str, Any]]]:
    """Fetch ``*Share`` rows grouped by record ID for a batch of CRM records."""
    spec = SHARE_TABLE_SPEC.get(sobject)
    if spec is None or not record_ids:
        return {}
    share_table, fk_field, access_field = spec
    validated = [_validate_sf_id(rid) for rid in record_ids]
    grouped: dict[str, list[dict[str, Any]]] = {rid: [] for rid in validated}
    for offset in range(0, len(validated), _ID_BATCH_SIZE):
        chunk = validated[offset : offset + _ID_BATCH_SIZE]
        in_clause = ", ".join(f"'{rid}'" for rid in chunk)
        soql = (
            f"SELECT {fk_field}, UserOrGroupId, {access_field}, RowCause "
            f"FROM {share_table} WHERE {fk_field} IN ({in_clause})"
        )
        rows = await soql_query_all(
            http, instance_url=instance_url, api_version=api_version, soql=soql
        )
        for row in rows:
            parent_id = row.get(fk_field)
            if isinstance(parent_id, str) and parent_id in grouped:
                grouped[parent_id].append(row)
    return grouped


async def fetch_user_record_access(
    http: httpx.AsyncClient,
    *,
    instance_url: str,
    api_version: str,
    record_ids: Sequence[str],
) -> dict[str, list[dict[str, Any]]]:
    """Fetch explicit ``UserRecordAccess`` rows grouped by ``RecordId``."""
    if not record_ids:
        return {}
    validated = [_validate_sf_id(rid) for rid in record_ids]
    grouped: dict[str, list[dict[str, Any]]] = {rid: [] for rid in validated}
    for offset in range(0, len(validated), _ID_BATCH_SIZE):
        chunk = validated[offset : offset + _ID_BATCH_SIZE]
        in_clause = ", ".join(f"'{rid}'" for rid in chunk)
        soql = (
            "SELECT RecordId, UserId, HasReadAccess "
            f"FROM UserRecordAccess WHERE RecordId IN ({in_clause})"
        )
        rows = await soql_query_all(
            http, instance_url=instance_url, api_version=api_version, soql=soql
        )
        for row in rows:
            rec_id = row.get("RecordId")
            if isinstance(rec_id, str) and rec_id in grouped:
                grouped[rec_id].append(row)
    return grouped


async def get_deleted_ids(
    http: httpx.AsyncClient,
    *,
    instance_url: str,
    api_version: str,
    sobject: str,
    start_iso: str,
    end_iso: str,
) -> frozenset[str]:
    """Call Salesforce Replication API ``getDeleted`` for ``sobject``.

    Raises :class:`CursorExpiredError` if the cursor window is expired or
    outside Salesforce's 30-day replication window. Non-replicable objects
    (e.g. ``Knowledge__kav`` in orgs where replication is disabled) return an
    empty set so archival/deletion is still handled via SOQL status checks.
    """
    safe_sobject = quote(sobject, safe="")
    url = f"{_data_base(instance_url, api_version)}/sobjects/{safe_sobject}/deleted/"
    response = await _request(
        http,
        url,
        params={"start": start_iso, "end": end_iso},
        allow_not_replicable=(sobject == "Knowledge__kav"),
    )
    if response.status_code >= 400:
        return frozenset()
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "salesforce getDeleted returned a non-JSON body",
            code="salesforce_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "salesforce getDeleted returned an unexpected shape",
            code="salesforce_api_error",
        )
    raw_deleted = payload.get("deletedRecords")
    if not isinstance(raw_deleted, list):
        return frozenset()
    ids: set[str] = set()
    for item in raw_deleted:
        if isinstance(item, Mapping):
            rec_id = item.get("id")
            if isinstance(rec_id, str) and rec_id:
                ids.add(rec_id)
    return frozenset(ids)


def classify_principal_id(sf_id: str) -> str:
    """Classify a Salesforce 15/18-char ID prefix into a normalized principal type."""
    if sf_id.startswith("005"):
        return "user"
    if sf_id.startswith("00G"):
        return "group"
    if sf_id.startswith("00E"):
        return "role"
    if sf_id.startswith(("0MI", "0M4")):
        return "territory"
    return "unknown"


def _resolve_user_email(
    user_id: object,
    inline_user: object,
    users_by_id: Mapping[str, Mapping[str, object]],
) -> tuple[str | None, bool]:
    """Resolve ``(email, is_active)`` for a Salesforce user reference."""
    if isinstance(inline_user, Mapping):
        inline_active = inline_user.get("IsActive")
        inline_email = inline_user.get("Email")
        if inline_active is False:
            return (inline_email if isinstance(inline_email, str) else None), False
        if isinstance(inline_email, str) and inline_email:
            return inline_email, (inline_active is not False)
    if isinstance(user_id, str) and user_id in users_by_id:
        record = users_by_id[user_id]
        email = record.get("email")
        active = record.get("active") is True
        return (email if isinstance(email, str) and email else None), active
    return None, False


def normalize_record_acl(
    record: Mapping[str, Any],
    *,
    sobject: str,
    share_rows: Sequence[Mapping[str, Any]],
    user_record_access_rows: Sequence[Mapping[str, Any]],
    users_by_id: Mapping[str, Mapping[str, object]],
) -> dict[str, object]:
    """Normalize a Salesforce record's owner + shares + URA into ``acl.map_acl``'s shape."""
    grants: list[dict[str, object]] = []

    # 1. Record Owner grant (always direct).
    owner_id = record.get("OwnerId")
    owner_obj = record.get("Owner")
    if isinstance(owner_id, str) and owner_id:
        owner_type = classify_principal_id(owner_id)
        if owner_type == "user":
            owner_email, owner_active = _resolve_user_email(owner_id, owner_obj, users_by_id)
            if owner_email is not None:
                grants.append(
                    {
                        "principal_type": "user",
                        "email": owner_email,
                        "access_level": "Owner",
                        "row_cause": "Owner",
                        "direct": True,
                        "active": owner_active,
                    }
                )
        else:
            # Queue-owned Cases/Leads (00G...) or non-user owners fail closed.
            grants.append(
                {
                    "principal_type": owner_type,
                    "principal_id": owner_id,
                    "access_level": "Owner",
                    "row_cause": "Owner",
                    "direct": True,
                }
            )

    # 2. Explicit *Share rows.
    spec = SHARE_TABLE_SPEC.get(sobject)
    access_field = spec[2] if spec is not None else "AccessLevel"
    for row in share_rows:
        principal_id = row.get("UserOrGroupId")
        if not isinstance(principal_id, str) or not principal_id:
            continue
        raw_level = row.get(access_field)
        if not isinstance(raw_level, str):
            raw_level = row.get("AccessLevel")
        row_cause = row.get("RowCause")
        cause_str = row_cause if isinstance(row_cause, str) else "Unknown"
        direct = cause_str in _DIRECT_ROW_CAUSES
        common_flags: dict[str, object] = {}
        for flag in ("deleted", "expirationTime", "expires_at", "view"):
            if flag in row:
                common_flags[flag] = row[flag]

        ptype = classify_principal_id(principal_id)
        if ptype == "user":
            email, active = _resolve_user_email(principal_id, row.get("UserOrGroup"), users_by_id)
            grants.append(
                {
                    "principal_type": "user",
                    "email": email or "",
                    "access_level": raw_level,
                    "row_cause": cause_str,
                    "direct": direct,
                    "active": active,
                    **common_flags,
                }
            )
        else:
            grants.append(
                {
                    "principal_type": ptype,
                    "principal_id": principal_id,
                    "access_level": raw_level,
                    "row_cause": cause_str,
                    "direct": direct,
                    **common_flags,
                }
            )

    # 3. Explicit UserRecordAccess evaluations.
    for ura in user_record_access_rows:
        uid = ura.get("UserId")
        has_read = ura.get("HasReadAccess")
        if not isinstance(uid, str) or not uid:
            continue
        email, active = _resolve_user_email(uid, ura.get("User"), users_by_id)
        common_flags = {}
        for flag in ("deleted", "expirationTime", "expires_at", "view"):
            if flag in ura:
                common_flags[flag] = ura[flag]
        grants.append(
            {
                "principal_type": "user",
                "email": email or "",
                "access_level": "Read" if has_read is True else "None",
                "row_cause": "UserRecordAccess",
                "direct": ura.get("direct", True) is True,
                "has_read_access": has_read is True,
                "active": active,
                **common_flags,
            }
        )

    # 4. Public Knowledge Base articles (Online + IsVisibleInPkb=True).
    if (
        sobject == "Knowledge__kav"
        and record.get("IsVisibleInPkb") is True
        and record.get("PublishStatus", "Online") == "Online"
    ):
        grants.append(
            {
                "principal_type": "public",
                "access_level": "Read",
                "row_cause": "PublicKnowledgeBase",
                "direct": True,
            }
        )

    # 5. Note.IsPrivate=True disables inherited/parent access (direct owner only).
    inherited_disabled = sobject == "Note" and record.get("IsPrivate") is True

    return {
        "grants": grants,
        "inherited_disabled": inherited_disabled,
    }


__all__ = (
    "DEFAULT_API_VERSION",
    "LOGIN_HOST_BASE",
    "SF_ID_RE",
    "SHARE_TABLE_SPEC",
    "classify_principal_id",
    "fetch_active_users",
    "fetch_share_rows",
    "fetch_user_record_access",
    "fetch_userinfo_email",
    "get_deleted_ids",
    "normalize_record_acl",
    "soql_query_all",
    "soql_query_page",
)
