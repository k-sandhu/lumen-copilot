"""Thin ServiceNow Table API REST helpers — plain httpx, no vendor SDK (ADR-0019 §4/§5).

Every function takes the **framework-supplied guarded client** (``run.http`` —
already authenticated, host-pinned to the validated ``<instance>.service-now.com``
host) and returns plain dict/list projections of ServiceNow Table API JSON
responses; nothing vendor-typed escapes to callers (ADR-0004).

Supported ServiceNow Table API endpoints:

* ``GET /api/now/table/sys_user`` — identity probe & referenced user resolution;
* ``GET /api/now/table/kb_knowledge_base`` — knowledge base metadata & criteria;
* ``GET /api/now/table/user_criteria`` — KB user criteria definitions;
* ``GET /api/now/table/kb_knowledge`` — knowledge base articles;
* ``GET /api/now/table/incident`` — ITSM incidents;
* ``GET /api/now/table/change_request`` — ITSM change requests;
* ``GET /api/now/table/sys_audit_delete`` — deleted-record reconciliation.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote

import httpx

from app.connectors.base import ConnectorConfigError, ConnectorError, CursorExpiredError

# Valid ServiceNow SaaS instance hostname: <instance>.service-now.com (bare lowercase).
_INSTANCE_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.service-now\.com$")

# Valid ServiceNow sys_id / encoded-query token characters (prevents query injection).
_SYS_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Exact tables this read-only connector is permitted to query.
_ALLOWED_TABLES = frozenset(
    {
        "kb_knowledge",
        "kb_knowledge_base",
        "user_criteria",
        "incident",
        "change_request",
        "sys_user",
        "sys_audit_delete",
    }
)

# Bounded 429 retry handling.
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 30.0

# Table API pagination bounds.
_PAGE_LIMIT = 100
_MAX_PAGINATION_PAGES = 200
_ID_LOOKUP_BATCH_SIZE = 50

# Explicit field projections to keep responses lean and avoid pulling unused PII.
KB_ARTICLE_FIELDS = (
    "sys_id,number,short_description,text,wiki,kb_knowledge_base,kb_category,"
    "workflow_state,active,author,can_read_user_criteria,cannot_read_user_criteria,"
    "sys_updated_on,sys_created_on"
)
KB_BASE_FIELDS = (
    "sys_id,title,active,can_read_user_criteria,cannot_read_user_criteria,"
    "owner,kb_managers,sys_updated_on"
)
USER_CRITERIA_FIELDS = (
    "sys_id,name,active,user,group,role,company,department,location,"
    "match_all,advanced,script,sys_updated_on"
)
INCIDENT_FIELDS = (
    "sys_id,number,short_description,description,comments,state,priority,"
    "urgency,impact,category,caller_id,assigned_to,assignment_group,"
    "watch_list,opened_by,active,sys_updated_on,sys_created_on"
)
CHANGE_REQUEST_FIELDS = (
    "sys_id,number,short_description,description,justification,"
    "implementation_plan,backout_plan,test_plan,comments,state,type,risk,"
    "priority,requested_by,assigned_to,assignment_group,watch_list,opened_by,"
    "active,sys_updated_on,sys_created_on"
)
SYS_USER_FIELDS = "sys_id,email,user_name,name,active"
SYS_AUDIT_DELETE_FIELDS = "sys_id,tablename,documentkey,sys_created_on,sys_updated_on"


def validate_instance_host(raw: object) -> str:
    """Validate and normalize a bare ``<instance>.service-now.com`` hostname."""
    if not isinstance(raw, str):
        raise ConnectorConfigError(
            "instance_host must be a bare <instance>.service-now.com hostname",
            code="invalid_instance_host",
        )
    host = raw.strip().casefold()
    if not _INSTANCE_HOST_RE.fullmatch(host):
        raise ConnectorConfigError(
            "instance_host must be a bare <instance>.service-now.com hostname",
            code="invalid_instance_host",
        )
    return host


def _table_url(instance_host: str, table: str) -> str:
    host = validate_instance_host(instance_host)
    if table not in _ALLOWED_TABLES:
        raise ConnectorError(
            f"servicenow table {table!r} is not allowlisted",
            code="servicenow_api_error",
        )
    return f"https://{host}/api/now/table/{quote(table, safe='')}"


def _retry_after_seconds(response: httpx.Response) -> float:
    raw = response.headers.get("Retry-After", "1")
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 1.0
    return max(0.0, min(seconds, _MAX_RETRY_AFTER_SECONDS))


async def _request(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
) -> httpx.Response:
    """One guarded GET with bounded 429 backoff; typed errors, never vendor ones."""
    last_status = 0
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await http.get(
                url,
                params=params,
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"servicenow api unreachable: {type(exc).__name__}",
                code="servicenow_unreachable",
            ) from exc
        if response.status_code == 429:
            last_status = 429
            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_after_seconds(response))
            continue
        if response.status_code == 410:
            raise CursorExpiredError("servicenow sync cursor expired (HTTP 410)")
        if response.status_code >= 400:
            raise ConnectorError(
                f"servicenow api returned {response.status_code}",
                code="servicenow_api_error",
            )
        return response
    raise ConnectorError(
        f"servicenow api returned {last_status}",
        code="servicenow_rate_limited",
    )


async def _request_json(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
) -> tuple[dict[str, Any], httpx.Headers]:
    response = await _request(http, url, params=params)
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConnectorError(
            "servicenow api returned a non-JSON body",
            code="servicenow_api_error",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorError(
            "servicenow api returned an unexpected shape",
            code="servicenow_api_error",
        )
    return payload, response.headers


def extract_field_value(record: Mapping[str, Any], key: str) -> str:
    """Extract the scalar value from a ServiceNow field (plain or ref dict)."""
    raw = record.get(key)
    if isinstance(raw, Mapping):
        value = raw.get("value")
        return value.strip() if isinstance(value, str) else ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return str(raw)
    return ""


def extract_display_value(record: Mapping[str, Any], key: str) -> str:
    """Extract the display string from a ServiceNow field, falling back to its value."""
    raw = record.get(key)
    if isinstance(raw, Mapping):
        display = raw.get("display_value")
        if isinstance(display, str) and display.strip():
            return display.strip()
        value = raw.get("value")
        return value.strip() if isinstance(value, str) else ""
    if isinstance(raw, str):
        return raw.strip()
    return ""


def parse_bool_field(record: Mapping[str, Any], key: str, *, default: bool = False) -> bool:
    """Parse ServiceNow boolean fields (bool, ``'true'``/``'false'``, or ref dict)."""
    raw = record.get(key)
    if isinstance(raw, Mapping):
        raw = raw.get("value")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().casefold()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
    return default


def split_csv_values(raw: str) -> tuple[str, ...]:
    """Split a ServiceNow comma-separated list field (sys_ids / emails) without duplicates."""
    if not raw:
        return ()
    seen: set[str] = set()
    out: list[str] = []
    for part in raw.split(","):
        item = part.strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _has_more_rows(
    headers: httpx.Headers,
    *,
    offset: int,
    batch_len: int,
    limit: int,
) -> bool:
    """Determine whether a Table API offset page has subsequent pages."""
    if batch_len == 0:
        return False
    total_header = headers.get("X-Total-Count")
    if total_header is not None:
        try:
            total = int(total_header)
        except ValueError:
            pass
        else:
            return offset + batch_len < total
    return batch_len >= limit


async def list_table_page(
    http: httpx.AsyncClient,
    *,
    instance_host: str,
    table: str,
    query: str = "",
    fields: str = "",
    offset: int = 0,
    limit: int = _PAGE_LIMIT,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch one paginated page from ``/api/now/table/{table}``."""
    params: dict[str, str] = {
        "sysparm_limit": str(limit),
        "sysparm_offset": str(offset),
        "sysparm_exclude_reference_link": "true",
        "sysparm_display_value": "all",
    }
    if query:
        params["sysparm_query"] = query
    if fields:
        params["sysparm_fields"] = fields

    payload, headers = await _request_json(http, _table_url(instance_host, table), params=params)
    raw_result = payload.get("result")
    if raw_result is None:
        return [], False
    if not isinstance(raw_result, list):
        raise ConnectorError(
            f"servicenow table {table} returned non-list result",
            code="servicenow_api_error",
        )
    rows = [item for item in raw_result if isinstance(item, dict)]
    has_more = _has_more_rows(headers, offset=offset, batch_len=len(raw_result), limit=limit)
    return rows, has_more


async def list_all_table_records(
    http: httpx.AsyncClient,
    *,
    instance_host: str,
    table: str,
    query: str = "",
    fields: str = "",
    limit: int = _PAGE_LIMIT,
) -> list[dict[str, Any]]:
    """Collect all pages from ``/api/now/table/{table}`` under a defensive page cap."""
    rows: list[dict[str, Any]] = []
    offset = 0
    for _ in range(_MAX_PAGINATION_PAGES):
        batch, has_more = await list_table_page(
            http,
            instance_host=instance_host,
            table=table,
            query=query,
            fields=fields,
            offset=offset,
            limit=limit,
        )
        rows.extend(batch)
        if not has_more:
            return rows
        offset += len(batch)
        if not batch:
            return rows
    raise ConnectorError(
        f"servicenow pagination exceeded safety limit on {table}",
        code="servicenow_api_error",
    )


async def fetch_me_email(http: httpx.AsyncClient, *, instance_host: str) -> str | None:
    """Cheap authenticated identity & health probe against ``sys_user``."""
    rows, _ = await list_table_page(
        http,
        instance_host=instance_host,
        table="sys_user",
        query="user_name=javascript:gs.getUserName()",
        fields=SYS_USER_FIELDS,
        offset=0,
        limit=1,
    )
    if not rows:
        return None
    email = extract_field_value(rows[0], "email")
    return email or None


async def fetch_records_by_sys_ids(
    http: httpx.AsyncClient,
    *,
    instance_host: str,
    table: str,
    sys_ids: Sequence[str],
    fields: str,
) -> dict[str, dict[str, Any]]:
    """Batch-fetch records by ``sys_idIN...`` and index them by ``sys_id``."""
    safe_ids = [sid for sid in sys_ids if _SYS_ID_RE.fullmatch(sid)]
    if not safe_ids:
        return {}
    records: dict[str, dict[str, Any]] = {}
    for start in range(0, len(safe_ids), _ID_LOOKUP_BATCH_SIZE):
        chunk = safe_ids[start : start + _ID_LOOKUP_BATCH_SIZE]
        query = f"sys_idIN{','.join(chunk)}"
        batch = await list_all_table_records(
            http,
            instance_host=instance_host,
            table=table,
            query=query,
            fields=fields,
        )
        for row in batch:
            sid = extract_field_value(row, "sys_id")
            if sid:
                records[sid] = row
    return records


async def fetch_kb_bases(
    http: httpx.AsyncClient,
    *,
    instance_host: str,
    kb_base_ids: Sequence[str] = (),
) -> dict[str, dict[str, Any]]:
    """Fetch knowledge bases (filtered by ``kb_base_ids`` when provided)."""
    query = "active=true"
    if kb_base_ids:
        query = f"active=true^sys_idIN{','.join(kb_base_ids)}"
    rows = await list_all_table_records(
        http,
        instance_host=instance_host,
        table="kb_knowledge_base",
        query=query,
        fields=KB_BASE_FIELDS,
    )
    return {
        extract_field_value(row, "sys_id"): row
        for row in rows
        if extract_field_value(row, "sys_id")
    }


__all__ = (
    "CHANGE_REQUEST_FIELDS",
    "INCIDENT_FIELDS",
    "KB_ARTICLE_FIELDS",
    "KB_BASE_FIELDS",
    "SYS_AUDIT_DELETE_FIELDS",
    "SYS_USER_FIELDS",
    "USER_CRITERIA_FIELDS",
    "extract_display_value",
    "extract_field_value",
    "fetch_kb_bases",
    "fetch_me_email",
    "fetch_records_by_sys_ids",
    "list_all_table_records",
    "list_table_page",
    "parse_bool_field",
    "split_csv_values",
    "validate_instance_host",
)
