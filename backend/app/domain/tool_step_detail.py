"""Pure domain redaction, bounding, and typed detail projection for run tool steps (#599).

Single centralized server-side policy for sanitizing tool arguments and structured
results before persistence (``run_steps``), streaming (``tool_call`` / ``tool_result``),
and API serialization (``GET /api/v1/runs/{runId}``).

Guarantees:
* **No raw secrets or full document bodies** — field-aware redaction checks secret
  key fragments, tool JSON Schema sensitivity annotations (``writeOnly``,
  ``format: "password"``, ``x-sensitive``, ``x-secret``), known document/file body
  fields, and inline secret token patterns (Bearer/Basic headers, ``sk-...``,
  ``ghp_...``, ``AKIA...``, JWTs, PEM private keys).
* **Bounded payloads with explicit byte accounting** — depth, collection length,
  string length, and total UTF-8 JSON byte budgets are strictly enforced.
  ``original_bytes`` is measured on the *redacted* structure (never raw secrets,
  avoiding secret-length side channels) and paired with ``retained_bytes``.
* **Explicit state taxonomy** — ``present``, ``empty``, ``missing``, ``redacted``,
  ``truncated`` plus step status ``called``, ``ok``, ``failed``, ``denied`` are
  never conflated.
* **Typed UUID-verified references** — extracts ``code_run`` and ``artifact``
  navigation links only when values parse as valid UUIDs.

Pure domain module (ADR-0004): zero I/O, zero framework/DB/adapter imports.
"""

from __future__ import annotations

import enum
import json
import re
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from app.domain.entities import RunStepKind

REDACTED_MARKER = "[REDACTED]"
TRUNCATED_DEPTH_MARKER = "[TRUNCATED: max depth exceeded]"
TRUNCATED_SUFFIX = "… [TRUNCATED]"

MAX_DEPTH = 6
MAX_STRING_CHARS = 2000
MAX_LIST_ITEMS = 50
MAX_DICT_KEYS = 50
MAX_DETAIL_BYTES = 8192
MAX_REDACTED_FIELDS = 32
MAX_SUMMARY_CHARS = 240

_SECRET_KEY_FRAGMENTS: tuple[str, ...] = (
    "secret",
    "token",
    "password",
    "passwd",
    "passphrase",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "private_key",
    "access_key",
    "client_secret",
    "cookie",
    "session_key",
    "bearer",
    "jwt",
    "signing_key",
    "encryption_key",
    "auth_header",
)

# Fields that hold full document or file bodies and must never be exposed raw in
# run-detail tool step payloads (#599).
_DOCUMENT_BODY_KEYS: frozenset[str] = frozenset(
    {
        "document_body",
        "document_content",
        "raw_content",
        "file_content",
        "body_text",
        "full_text",
        "raw_document",
        "passage_text",
        "chunk_text",
    }
)

_TOOL_SPECIFIC_BODY_KEYS: dict[str, frozenset[str]] = {
    "write_file": frozenset({"content"}),
}

_INLINE_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"\bBasic\s+[A-Za-z0-9+/=]{12,}", re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bgh[pou]_[A-Za-z0-9]{16,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
)

_TOOL_NAME_KEYS: tuple[str, ...] = ("tool", "name", "tool_name")

_DENIED_ERRORS: frozenset[str] = frozenset(
    {
        "approval_denied",
        "autonomy_denied",
        "tool_not_permitted",
        "code_execution_denied",
    }
)


class ToolPayloadState(str, enum.Enum):
    """Explicit server-classified state of a tool input or result payload (#599)."""

    PRESENT = "present"
    EMPTY = "empty"
    MISSING = "missing"
    REDACTED = "redacted"
    TRUNCATED = "truncated"


class ToolStepPhase(str, enum.Enum):
    """Whether a run step is the invocation request or its settled result."""

    CALL = "call"
    RESULT = "result"


class ToolStepStatus(str, enum.Enum):
    """Outcome status for a tool step."""

    CALLED = "called"
    OK = "ok"
    FAILED = "failed"
    DENIED = "denied"


@dataclass(frozen=True, slots=True)
class ToolPayloadDetail:
    """Bounded, server-redacted structured payload with explicit state and byte counts."""

    state: ToolPayloadState
    data: dict[str, object] | None = None
    summary: str | None = None
    redacted: bool = False
    redacted_fields: tuple[str, ...] = ()
    truncated: bool = False
    original_bytes: int | None = None
    retained_bytes: int | None = None

    def to_meta_dict(self) -> dict[str, object]:
        """Compact metadata dictionary for WS envelopes and ``run_steps.payload``."""
        meta: dict[str, object] = {
            "redacted": self.redacted,
            "truncated": self.truncated,
        }
        if self.redacted_fields:
            meta["redactedFields"] = list(self.redacted_fields)
        if self.original_bytes is not None:
            meta["originalBytes"] = self.original_bytes
        if self.retained_bytes is not None:
            meta["retainedBytes"] = self.retained_bytes
        return meta


@dataclass(frozen=True, slots=True)
class ToolStepReference:
    """Typed, UUID-verified navigation reference extracted from a safe tool result."""

    kind: Literal["artifact", "code_run"]
    id: str
    label: str | None = None


@dataclass(frozen=True, slots=True)
class ToolStepDetail:
    """Typed inspection detail for a ``tool_call`` or ``tool_result`` run step (#599)."""

    tool: str
    call_id: str | None
    phase: ToolStepPhase
    status: ToolStepStatus
    duration_ms: int | None = None
    risk_tier: str | None = None
    requires_approval: bool | None = None
    hit_count: int | None = None
    error: str | None = None
    denied_reason: str | None = None
    summary: str | None = None
    arguments: ToolPayloadDetail | None = None
    result: ToolPayloadDetail | None = None
    references: tuple[ToolStepReference, ...] = ()


def _encode_json_bytes(value: object) -> int:
    """UTF-8 byte length of compact JSON serialization (safe fallback on odd types)."""
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    )


def _is_secret_key(key: str) -> bool:
    lower = key.lower().replace("-", "_")
    return any(frag in lower for frag in _SECRET_KEY_FRAGMENTS)


def _is_body_key(key: str, *, tool_name: str | None) -> bool:
    lower = key.lower().replace("-", "_")
    if lower in _DOCUMENT_BODY_KEYS:
        return True
    if tool_name and lower in _TOOL_SPECIFIC_BODY_KEYS.get(tool_name, frozenset()):
        return True
    return False


def _is_schema_sensitive(prop_schema: object) -> bool:
    if not isinstance(prop_schema, dict):
        return False
    if prop_schema.get("writeOnly") is True:
        return True
    if prop_schema.get("format") == "password":
        return True
    if prop_schema.get("x-sensitive") is True or prop_schema.get("x-secret") is True:
        return True
    return False


def _child_schema(schema: object, key: str) -> dict[str, Any] | None:
    if not isinstance(schema, dict):
        return None
    props = schema.get("properties")
    if isinstance(props, dict):
        child = props.get(key)
        if isinstance(child, dict):
            return child
    return None


def _item_schema(schema: object) -> dict[str, Any] | None:
    if not isinstance(schema, dict):
        return None
    items = schema.get("items")
    return items if isinstance(items, dict) else None


def scrub_inline_secrets(text: str) -> tuple[str, bool]:
    """Replace inline credential/token patterns inside a string with ``[REDACTED]``."""
    redacted = False
    out = text
    for pattern in _INLINE_SECRET_PATTERNS:
        replaced, count = pattern.subn(REDACTED_MARKER, out)
        if count > 0:
            redacted = True
            out = replaced
    return out, redacted


def _record_field(fields: list[str], seen: set[str], path: str) -> None:
    if path and path not in seen and len(fields) < MAX_REDACTED_FIELDS:
        seen.add(path)
        fields.append(path)


def _redact_value(
    value: object,
    *,
    tool_name: str | None,
    schema: object,
    path: str,
    fields: list[str],
    seen_fields: set[str],
) -> tuple[object, bool]:
    """Phase A: recursive field-aware and inline-pattern redaction (no truncation yet)."""
    if isinstance(value, dict):
        redacted_any = False
        out: dict[str, object] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            child_path = f"{path}.{key}" if path else key
            prop_schema = _child_schema(schema, key)
            if (
                _is_secret_key(key)
                or _is_body_key(key, tool_name=tool_name)
                or _is_schema_sensitive(prop_schema)
            ):
                out[key] = REDACTED_MARKER
                redacted_any = True
                _record_field(fields, seen_fields, child_path)
            else:
                cleaned, child_redacted = _redact_value(
                    item,
                    tool_name=tool_name,
                    schema=prop_schema,
                    path=child_path,
                    fields=fields,
                    seen_fields=seen_fields,
                )
                out[key] = cleaned
                if child_redacted:
                    redacted_any = True
        return out, redacted_any
    if isinstance(value, list | tuple):
        redacted_any = False
        item_sch = _item_schema(schema)
        out_list: list[object] = []
        for idx, item in enumerate(value):
            child_path = f"{path}[{idx}]" if path else f"[{idx}]"
            cleaned, child_redacted = _redact_value(
                item,
                tool_name=tool_name,
                schema=item_sch,
                path=child_path,
                fields=fields,
                seen_fields=seen_fields,
            )
            out_list.append(cleaned)
            if child_redacted:
                redacted_any = True
        return out_list, redacted_any
    if isinstance(value, str):
        cleaned, hit = scrub_inline_secrets(value)
        if hit:
            _record_field(fields, seen_fields, path or "value")
        return cleaned, hit
    if value is None or isinstance(value, bool | int | float):
        return value, False
    # Non-JSON primitive fallback: stringify safely and scrub inline secrets.
    cleaned, hit = scrub_inline_secrets(str(value))
    if hit:
        _record_field(fields, seen_fields, path or "value")
    return cleaned, hit


def _bound_value(
    value: object,
    *,
    depth: int,
    max_depth: int,
    max_str: int,
    max_items: int,
    max_keys: int,
) -> tuple[object, bool]:
    """Phase B: structural bounding (depth, dict keys, list items, string length)."""
    if isinstance(value, dict):
        if depth >= max_depth:
            return TRUNCATED_DEPTH_MARKER, True
        truncated = False
        out: dict[str, object] = {}
        items = list(value.items())
        if len(items) > max_keys:
            truncated = True
            items = items[:max_keys]
        for key, item in items:
            bounded_item, child_trunc = _bound_value(
                item,
                depth=depth + 1,
                max_depth=max_depth,
                max_str=max_str,
                max_items=max_items,
                max_keys=max_keys,
            )
            out[str(key)] = bounded_item
            if child_trunc:
                truncated = True
        if len(value) > max_keys:
            out["_truncated_keys"] = len(value) - max_keys
        return out, truncated
    if isinstance(value, list):
        if depth >= max_depth:
            return TRUNCATED_DEPTH_MARKER, True
        truncated = False
        items = value
        if len(items) > max_items:
            truncated = True
            items = items[:max_items]
        out_list: list[object] = []
        for item in items:
            bounded_item, child_trunc = _bound_value(
                item,
                depth=depth + 1,
                max_depth=max_depth,
                max_str=max_str,
                max_items=max_items,
                max_keys=max_keys,
            )
            out_list.append(bounded_item)
            if child_trunc:
                truncated = True
        if len(value) > max_items:
            out_list.append(f"… [{len(value) - max_items} more items truncated]")
        return out_list, truncated
    if isinstance(value, str):
        if len(value) > max_str:
            return value[:max_str] + TRUNCATED_SUFFIX, True
        return value, False
    return value, False


def _enforce_byte_budget(
    redacted_dict: dict[str, object],
    *,
    max_bytes: int,
) -> tuple[dict[str, object], bool, int]:
    """Bound a redacted dict structurally and to ``max_bytes`` UTF-8 JSON bytes."""
    tiers: tuple[tuple[int, int, int, int], ...] = (
        (MAX_DEPTH, MAX_STRING_CHARS, MAX_LIST_ITEMS, MAX_DICT_KEYS),
        (5, 512, 20, 25),
        (4, 200, 10, 15),
        (3, 80, 5, 10),
    )
    truncated_any = False
    for max_depth, max_str, max_items, max_keys in tiers:
        bounded, tier_trunc = _bound_value(
            redacted_dict,
            depth=0,
            max_depth=max_depth,
            max_str=max_str,
            max_items=max_items,
            max_keys=max_keys,
        )
        assert isinstance(bounded, dict)
        retained_bytes = _encode_json_bytes(bounded)
        if retained_bytes <= max_bytes:
            return bounded, (truncated_any or tier_trunc), retained_bytes
        truncated_any = True

    # Final guaranteed-bounded fallback preview when keys alone exceed budget.
    preview: dict[str, object] = {
        "_truncated": True,
        "_key_count": len(redacted_dict),
        "_keys": [str(k)[:60] for k in list(redacted_dict.keys())[:20]],
    }
    return preview, True, _encode_json_bytes(preview)


def _merge_prior_meta(
    detail: ToolPayloadDetail, prior_meta: object
) -> ToolPayloadDetail:
    """Preserve redaction/truncation counts carried from write-time sanitization."""
    if not isinstance(prior_meta, dict):
        return detail
    prior_redacted = prior_meta.get("redacted") is True
    prior_truncated = prior_meta.get("truncated") is True
    prior_orig = prior_meta.get("originalBytes")
    prior_fields_raw = prior_meta.get("redactedFields")
    merged_fields: list[str] = list(detail.redacted_fields)
    seen = set(merged_fields)
    if isinstance(prior_fields_raw, list):
        for item in prior_fields_raw:
            if (
                isinstance(item, str)
                and item
                and item not in seen
                and len(merged_fields) < MAX_REDACTED_FIELDS
            ):
                seen.add(item)
                merged_fields.append(item)

    redacted = detail.redacted or prior_redacted
    truncated = detail.truncated or prior_truncated
    original_bytes = detail.original_bytes
    if isinstance(prior_orig, int) and not isinstance(prior_orig, bool) and prior_orig >= 0:
        original_bytes = max(original_bytes or 0, prior_orig)

    state = detail.state
    if truncated:
        state = ToolPayloadState.TRUNCATED
    elif redacted and state not in (ToolPayloadState.MISSING, ToolPayloadState.EMPTY):
        state = ToolPayloadState.REDACTED

    return ToolPayloadDetail(
        state=state,
        data=detail.data,
        summary=detail.summary,
        redacted=redacted,
        redacted_fields=tuple(merged_fields),
        truncated=truncated,
        original_bytes=original_bytes,
        retained_bytes=detail.retained_bytes,
    )


def sanitize_tool_payload(
    raw: object,
    *,
    tool_name: str | None = None,
    json_schema: dict[str, Any] | None = None,
    max_bytes: int = MAX_DETAIL_BYTES,
    prior_meta: object = None,
) -> ToolPayloadDetail:
    """Sanitize a tool's structured arguments or result payload into :class:`ToolPayloadDetail`."""
    if raw is None:
        return ToolPayloadDetail(
            state=ToolPayloadState.MISSING,
            data=None,
            redacted=False,
            truncated=False,
        )
    if not isinstance(raw, dict):
        raw = {"value": raw}
    if len(raw) == 0:
        detail = ToolPayloadDetail(
            state=ToolPayloadState.EMPTY,
            data={},
            redacted=False,
            truncated=False,
            original_bytes=2,
            retained_bytes=2,
        )
        return _merge_prior_meta(detail, prior_meta)

    redacted_fields: list[str] = []
    seen_fields: set[str] = set()
    redacted_obj, redacted = _redact_value(
        raw,
        tool_name=tool_name,
        schema=json_schema,
        path="",
        fields=redacted_fields,
        seen_fields=seen_fields,
    )
    assert isinstance(redacted_obj, dict)
    # Measure original_bytes on the redacted object so secret lengths never leak.
    original_bytes = _encode_json_bytes(redacted_obj)
    bounded, truncated, retained_bytes = _enforce_byte_budget(redacted_obj, max_bytes=max_bytes)

    if truncated:
        state = ToolPayloadState.TRUNCATED
    elif redacted:
        state = ToolPayloadState.REDACTED
    else:
        state = ToolPayloadState.PRESENT

    detail = ToolPayloadDetail(
        state=state,
        data=bounded,
        redacted=redacted,
        redacted_fields=tuple(redacted_fields),
        truncated=truncated,
        original_bytes=original_bytes,
        retained_bytes=retained_bytes,
    )
    return _merge_prior_meta(detail, prior_meta)


def _extract_tool_name(payload: dict[str, object]) -> str:
    for key in _TOOL_NAME_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "tool"


def _summarize_args(data: dict[str, object] | None, *, state: ToolPayloadState) -> str | None:
    """Safe compact one-line summary for collapsed tool-call rows (never raw JSON brace)."""
    if state is ToolPayloadState.MISSING:
        return None
    if state is ToolPayloadState.EMPTY or not data:
        return "no arguments"
    parts: list[str] = []
    for key, value in list(data.items())[:3]:
        if key.startswith("_"):
            continue
        if isinstance(value, str):
            snippet = value.replace("\n", " ").strip()
            if len(snippet) > 40:
                snippet = snippet[:40] + "…"
            parts.append(f"{key}={snippet}")
        elif isinstance(value, bool | int | float):
            parts.append(f"{key}={value}")
        elif isinstance(value, list):
            parts.append(f"{key}=[{len(value)} items]")
        elif isinstance(value, dict):
            parts.append(f"{key}={{…}}")
        else:
            parts.append(key)
    extra = len(data) - len(parts)
    line = ", ".join(parts)
    if extra > 0:
        line = f"{line} (+{extra} more)" if line else f"{extra} fields"
    return line[:MAX_SUMMARY_CHARS] if line else None


def _parse_uuid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate:
        return None
    try:
        return str(UUID(candidate))
    except ValueError:
        return None


def _extract_references(
    *,
    tool_name: str,
    result_data: dict[str, object] | None,
    step_payload: dict[str, object],
) -> tuple[ToolStepReference, ...]:
    """Extract UUID-verified ``code_run`` and ``artifact`` links from safe tool results."""
    refs: list[ToolStepReference] = []
    seen: set[tuple[str, str]] = set()

    def _add(
        kind: Literal["artifact", "code_run"],
        raw_id: object,
        label: str | None = None,
    ) -> None:
        parsed = _parse_uuid(raw_id)
        if parsed is None:
            return
        key = (kind, parsed)
        if key in seen:
            return
        seen.add(key)
        refs.append(ToolStepReference(kind=kind, id=parsed, label=label))

    sources: list[dict[str, object]] = []
    if isinstance(result_data, dict):
        sources.append(result_data)
    sources.append(step_payload)

    for src in sources:
        # Code-run refs: run_python uses "runId"; generic shapes use code_run_id/codeRunId.
        if tool_name == "run_python":
            _add("code_run", src.get("runId"), "Code run")
        _add("code_run", src.get("code_run_id"), "Code run")
        _add("code_run", src.get("codeRunId"), "Code run")

        # Single artifact reference (e.g. write_file)
        filename = src.get("filename")
        artifact_label = (
            filename.strip()[:80]
            if isinstance(filename, str) and filename.strip()
            else "Artifact"
        )
        _add("artifact", src.get("artifact_id"), artifact_label)
        _add("artifact", src.get("artifactId"), artifact_label)

        # Multiple artifact references (e.g. run_python)
        for list_key in ("artifactIds", "artifact_ids"):
            raw_list = src.get(list_key)
            if isinstance(raw_list, list):
                for idx, item in enumerate(raw_list):
                    _add("artifact", item, f"Artifact {idx + 1}")

    return tuple(refs)


def _extract_result_payload_source(payload: dict[str, object]) -> object:
    """Locate the structured result payload inside a ``tool_result`` step envelope."""
    if "payload" in payload:
        return payload.get("payload")
    # Legacy/custom steps without a nested "payload" key may still hold extra structured
    # fields beside the envelope framing keys.
    framing = {
        "callId",
        "tool",
        "name",
        "tool_name",
        "ok",
        "hitCount",
        "summary",
        "error",
        "deniedReason",
        "durationMs",
        "payloadMeta",
    }
    extras = {k: v for k, v in payload.items() if k not in framing}
    return extras if extras else None


def sanitize_step_payload(
    kind: RunStepKind,
    payload: dict[str, object],
    *,
    json_schema: dict[str, Any] | None = None,
    max_bytes: int = MAX_DETAIL_BYTES,
) -> dict[str, object]:
    """Return a server-redacted, bounded copy of a ``run_steps.payload`` dict (#599).

    Safe to call at both write time (``RunTranscriptSink.persist``) and read time
    (``RunsReadService.get``): already-sanitized payloads preserve their original
    truncation/redaction metadata idempotently.
    """
    out = dict(payload)
    if kind is RunStepKind.TOOL_CALL:
        tool_name = _extract_tool_name(out)
        if "args" in out and out["args"] is not None:
            sanitized = sanitize_tool_payload(
                out["args"],
                tool_name=tool_name,
                json_schema=json_schema,
                max_bytes=max_bytes,
                prior_meta=out.get("argsMeta"),
            )
            out["args"] = sanitized.data if sanitized.data is not None else {}
            if sanitized.redacted or sanitized.truncated:
                out["argsMeta"] = sanitized.to_meta_dict()
        return out

    if kind is RunStepKind.TOOL_RESULT:
        tool_name = _extract_tool_name(out)
        if isinstance(out.get("summary"), str):
            scrubbed_summary, _ = scrub_inline_secrets(str(out["summary"]))
            out["summary"] = scrubbed_summary[:MAX_SUMMARY_CHARS]
        raw_result = _extract_result_payload_source(out)
        if raw_result is not None:
            sanitized = sanitize_tool_payload(
                raw_result,
                tool_name=tool_name,
                json_schema=None,
                max_bytes=max_bytes,
                prior_meta=out.get("payloadMeta"),
            )
            if "payload" in out:
                out["payload"] = sanitized.data if sanitized.data is not None else {}
            else:
                # Scrub legacy top-level extras in place so no raw secret survives on step.payload.
                framing = {
                    "callId",
                    "tool",
                    "name",
                    "tool_name",
                    "ok",
                    "hitCount",
                    "summary",
                    "error",
                    "deniedReason",
                    "durationMs",
                    "payloadMeta",
                }
                for key in list(out.keys()):
                    if key not in framing:
                        del out[key]
                if sanitized.data:
                    out["payload"] = sanitized.data
            if sanitized.redacted or sanitized.truncated:
                out["payloadMeta"] = sanitized.to_meta_dict()
        return out

    return out


def _classify_result_status(
    *, ok: bool, error: str | None, denied_reason: str | None
) -> ToolStepStatus:
    if ok and not error:
        return ToolStepStatus.OK
    if denied_reason:
        return ToolStepStatus.DENIED
    if error and (error in _DENIED_ERRORS or "denied" in error.lower()):
        return ToolStepStatus.DENIED
    return ToolStepStatus.FAILED


def build_tool_step_detail(
    *,
    kind: RunStepKind,
    payload: dict[str, object],
    risk_tier: str | None = None,
    requires_approval: bool | None = None,
    json_schema: dict[str, Any] | None = None,
    max_bytes: int = MAX_DETAIL_BYTES,
) -> ToolStepDetail:
    """Build the typed :class:`ToolStepDetail` contract from a tool step payload (#599)."""
    tool_name = _extract_tool_name(payload)
    raw_call_id = payload.get("callId")
    call_id = raw_call_id if isinstance(raw_call_id, str) and raw_call_id else None

    if kind is RunStepKind.TOOL_CALL:
        raw_args = payload.get("args")
        args_detail = sanitize_tool_payload(
            raw_args,
            tool_name=tool_name,
            json_schema=json_schema,
            max_bytes=max_bytes,
            prior_meta=payload.get("argsMeta"),
        )
        summary = _summarize_args(args_detail.data, state=args_detail.state)
        return ToolStepDetail(
            tool=tool_name,
            call_id=call_id,
            phase=ToolStepPhase.CALL,
            status=ToolStepStatus.CALLED,
            risk_tier=risk_tier,
            requires_approval=requires_approval,
            summary=summary,
            arguments=ToolPayloadDetail(
                state=args_detail.state,
                data=args_detail.data,
                summary=summary,
                redacted=args_detail.redacted,
                redacted_fields=args_detail.redacted_fields,
                truncated=args_detail.truncated,
                original_bytes=args_detail.original_bytes,
                retained_bytes=args_detail.retained_bytes,
            ),
            result=None,
            references=(),
        )

    # TOOL_RESULT
    raw_ok = payload.get("ok")
    ok = raw_ok is not False
    raw_error = payload.get("error")
    error = raw_error if isinstance(raw_error, str) and raw_error else None
    raw_denied_reason = payload.get("deniedReason")
    denied_reason = (
        raw_denied_reason if isinstance(raw_denied_reason, str) and raw_denied_reason else None
    )
    status = _classify_result_status(ok=ok, error=error, denied_reason=denied_reason)

    raw_duration = payload.get("durationMs")
    duration_ms = (
        max(0, raw_duration)
        if isinstance(raw_duration, int) and not isinstance(raw_duration, bool)
        else None
    )
    raw_hits = payload.get("hitCount")
    hit_count = (
        max(0, raw_hits)
        if isinstance(raw_hits, int) and not isinstance(raw_hits, bool)
        else None
    )

    raw_summary = payload.get("summary")
    result_summary: str | None = None
    if isinstance(raw_summary, str) and raw_summary.strip():
        scrubbed, _ = scrub_inline_secrets(raw_summary.strip())
        result_summary = scrubbed[:MAX_SUMMARY_CHARS]
    elif error:
        result_summary = error

    raw_result = _extract_result_payload_source(payload)
    result_detail = sanitize_tool_payload(
        raw_result,
        tool_name=tool_name,
        json_schema=None,
        max_bytes=max_bytes,
        prior_meta=payload.get("payloadMeta"),
    )
    references = _extract_references(
        tool_name=tool_name,
        result_data=result_detail.data,
        step_payload=payload,
    )
    return ToolStepDetail(
        tool=tool_name,
        call_id=call_id,
        phase=ToolStepPhase.RESULT,
        status=status,
        duration_ms=duration_ms,
        risk_tier=risk_tier,
        requires_approval=requires_approval,
        hit_count=hit_count,
        error=error,
        denied_reason=denied_reason,
        summary=result_summary,
        arguments=None,
        result=ToolPayloadDetail(
            state=result_detail.state,
            data=result_detail.data,
            summary=result_summary,
            redacted=result_detail.redacted,
            redacted_fields=result_detail.redacted_fields,
            truncated=result_detail.truncated,
            original_bytes=result_detail.original_bytes,
            retained_bytes=result_detail.retained_bytes,
        ),
        references=references,
    )


__all__ = [
    "MAX_DEPTH",
    "MAX_DETAIL_BYTES",
    "MAX_DICT_KEYS",
    "MAX_LIST_ITEMS",
    "MAX_STRING_CHARS",
    "REDACTED_MARKER",
    "ToolPayloadDetail",
    "ToolPayloadState",
    "ToolStepDetail",
    "ToolStepPhase",
    "ToolStepReference",
    "ToolStepStatus",
    "build_tool_step_detail",
    "sanitize_step_payload",
    "sanitize_tool_payload",
    "scrub_inline_secrets",
]
