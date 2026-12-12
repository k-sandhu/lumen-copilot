"""Pure domain types and JSON-RPC 2.0 protocol helpers for the Lumen MCP Server (#1131).

Pure module (ADR-0004): zero I/O, zero FastAPI/SQLAlchemy imports, zero MCP-SDK
imports. Encodes the strict JSON-RPC 2.0 request/response envelope validation
(INV-8), protocol version negotiation, and the closed read-only T0 tool allow-list
exposed to external MCP hosts (Claude Desktop, Cursor, VS Code, IDEs).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# --- JSON-RPC 2.0 standard constants ----------------------------------------

JSONRPC_VERSION = "2.0"

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603

# --- MCP Streamable-HTTP protocol metadata ----------------------------------

SUPPORTED_MCP_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
DEFAULT_MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_PROTOCOL_HEADER = "MCP-Protocol-Version"

# --- Closed T0 read-only tool allow-list (spec 0004 §2.5 / INV-7) -----------
#
# Only these four read-only corpus tools may be listed or invoked through the
# external Lumen MCP Server. Write/side-effecting tools (write_file, run_python,
# web_search, etc.) are structurally excluded and never offered or executable.
MCP_SERVER_ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        "search_passages",
        "find_documents",
        "read_document",
        "list_spaces",
    }
)

MCP_READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


@dataclass(frozen=True, slots=True)
class JsonRpcRequest:
    """A validated JSON-RPC 2.0 request or notification."""

    method: str
    params: dict[str, Any]
    id: str | int | None
    is_notification: bool


@dataclass(frozen=True, slots=True)
class McpResponse:
    """Service-layer HTTP response projection for Streamable-HTTP MCP.

    ``payload is None`` indicates a 202 Accepted empty body (used for JSON-RPC
    notifications such as ``notifications/initialized`` per Streamable-HTTP).
    """

    http_status: int
    payload: dict[str, Any] | None
    protocol_version: str = DEFAULT_MCP_PROTOCOL_VERSION


def negotiate_protocol_version(requested: object) -> str:
    """Return a mutually supported MCP protocol version string."""
    if isinstance(requested, str) and requested in SUPPORTED_MCP_PROTOCOL_VERSIONS:
        return requested
    return DEFAULT_MCP_PROTOCOL_VERSION


def jsonrpc_result(req_id: str | int | None, result: dict[str, Any]) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 success response envelope."""
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": req_id,
        "result": result,
    }


def jsonrpc_error(
    req_id: str | int | None,
    code: int,
    message: str,
    *,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 error response envelope."""
    error_body: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error_body["data"] = data
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": req_id,
        "error": error_body,
    }


def _extract_safe_id(raw: object) -> str | int | None:
    if not isinstance(raw, dict) or "id" not in raw:
        return None
    candidate = raw["id"]
    if candidate is None or (isinstance(candidate, str | int) and not isinstance(candidate, bool)):
        return candidate
    return None


def parse_jsonrpc_request(
    raw: object,
) -> tuple[JsonRpcRequest | None, dict[str, Any] | None]:
    """Validate an untrusted decoded JSON payload against JSON-RPC 2.0 (INV-8).

    Returns ``(request, None)`` on success or ``(None, error_envelope)`` on a
    malformed envelope. Rejects non-objects, batch arrays, missing/wrong
    ``jsonrpc`` version, blank/non-string ``method``, non-object ``params``,
    and invalid ``id`` types (including ``bool``).
    """
    if not isinstance(raw, dict):
        return None, jsonrpc_error(
            None,
            JSONRPC_INVALID_REQUEST,
            "Invalid JSON-RPC request: body must be a JSON object.",
        )

    safe_id = _extract_safe_id(raw)

    if raw.get("jsonrpc") != JSONRPC_VERSION:
        return None, jsonrpc_error(
            safe_id,
            JSONRPC_INVALID_REQUEST,
            "Invalid JSON-RPC request: 'jsonrpc' must be '2.0'.",
        )

    is_notification = "id" not in raw
    req_id: str | int | None = None
    if not is_notification:
        raw_id = raw["id"]
        if raw_id is not None and (isinstance(raw_id, bool) or not isinstance(raw_id, str | int)):
            return None, jsonrpc_error(
                None,
                JSONRPC_INVALID_REQUEST,
                "Invalid JSON-RPC request: 'id' must be a string, integer, or null.",
            )
        req_id = raw_id

    method = raw.get("method")
    if not isinstance(method, str) or not method.strip():
        return None, jsonrpc_error(
            req_id,
            JSONRPC_INVALID_REQUEST,
            "Invalid JSON-RPC request: 'method' must be a non-empty string.",
        )

    raw_params = raw.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict) and all(isinstance(k, str) for k in raw_params):
        params = dict(raw_params)
    else:
        return None, jsonrpc_error(
            req_id,
            JSONRPC_INVALID_PARAMS,
            "Invalid JSON-RPC request: 'params' must be a JSON object when provided.",
        )

    return (
        JsonRpcRequest(
            method=method.strip(),
            params=params,
            id=req_id,
            is_notification=is_notification,
        ),
        None,
    )


__all__ = [
    "DEFAULT_MCP_PROTOCOL_VERSION",
    "JSONRPC_INTERNAL_ERROR",
    "JSONRPC_INVALID_PARAMS",
    "JSONRPC_INVALID_REQUEST",
    "JSONRPC_METHOD_NOT_FOUND",
    "JSONRPC_PARSE_ERROR",
    "JSONRPC_VERSION",
    "MCP_PROTOCOL_HEADER",
    "MCP_READ_ONLY_ANNOTATIONS",
    "MCP_SERVER_ALLOWED_TOOLS",
    "SUPPORTED_MCP_PROTOCOL_VERSIONS",
    "JsonRpcRequest",
    "McpResponse",
    "jsonrpc_error",
    "jsonrpc_result",
    "negotiate_protocol_version",
    "parse_jsonrpc_request",
]
