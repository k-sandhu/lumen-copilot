"""Governed read-only Lumen Copilot MCP Server service (#1131).

Exposes Lumen Copilot's permissioned enterprise corpus to external MCP hosts
(Claude Desktop, Cursor, VS Code, IDEs) over Streamable-HTTP JSON-RPC 2.0.

Invariants enforced structurally:

* **INV-1 / INV-2 (tenancy & permissions):** every tool call runs with the
  JWT-verified :class:`Principal` through the existing ``retrieval/`` and
  tenant-scoped repository chokepoints. Cross-tenant and unauthorized documents
  are excluded from search/discovery and return an identical non-disclosing not
  found result on ``read_document``.
* **INV-4 (authn):** identity is resolved upstream in ``app/auth/`` before this
  service is constructed; no token decoding occurs here.
* **INV-6 (audit):** every ``tools/call`` flows through :class:`ToolRunner`
  (emitting ``tool.invoked`` / ``tool.result`` + ``tool_invocations``), search
  and discovery emit ``retrieval.query`` (with query hash only — never raw query
  text), successful document reads emit ``document.viewed``, and denials
  (disabled server, unknown/write tool, hidden/cross-tenant document) emit
  durable ``permission.denied`` events through :class:`PermissionDeniedContext`.
* **INV-7 (read-before-write):** only the four T0 read-only corpus tools
  (``search_passages``, ``find_documents``, ``read_document``, ``list_spaces``)
  are admitted; write/side-effecting tools are never listed or executable.
* **Kill-switch:** controlled by ``Settings.mcp_server_enabled`` (default
  ``True``) plus per-tenant ``tenant_tool_policy`` overrides; disabling fails
  closed with an audited ``permission.denied`` event.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal
from app.core.config import Settings
from app.core.errors import ForbiddenError
from app.db.repositories import (
    CollectionRepository,
    GrantRepository,
    GroupRepository,
    TenantToolPolicyRepository,
    ToolInvocationRepository,
)
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AuditOutcome
from app.domain.llm import ToolCall
from app.domain.mcp_server import (
    DEFAULT_MCP_PROTOCOL_VERSION,
    JSONRPC_INVALID_PARAMS,
    JSONRPC_METHOD_NOT_FOUND,
    JSONRPC_PARSE_ERROR,
    MCP_READ_ONLY_ANNOTATIONS,
    MCP_SERVER_ALLOWED_TOOLS,
    JsonRpcRequest,
    McpResponse,
    jsonrpc_error,
    jsonrpc_result,
    negotiate_protocol_version,
    parse_jsonrpc_request,
)
from app.domain.tools import (
    ERROR_NOT_FOUND,
    ERROR_NOT_PERMITTED,
    RiskTier,
    ToolHandlerResult,
    ToolResult,
)
from app.retrieval import RetrievalService
from app.services.audit import AuditSink, PermissionDeniedContext
from app.services.tools.registry import get_tool, registered_names
from app.services.tools.runner import ToolRunner, hash_args
from app.services.tools.types import ToolContext, ToolDefinition

_SERVER_NAME = "lumen-copilot"
_SERVER_INSTRUCTIONS = (
    "Governed read-only access to your permitted Lumen Copilot enterprise knowledge "
    "corpus. Every search, document lookup, and space listing enforces your Lumen "
    "permissions and is recorded in the tenant audit trail."
)
_LIST_SPACES_DEFAULT_LIMIT = 50
_LIST_SPACES_MAX_LIMIT = 100


def _hash_query(query: str) -> str:
    """Non-reversible SHA-256 query hash for ``retrieval.query`` audit rows."""
    return hashlib.sha256(query.encode("utf-8")).hexdigest()


def _safe_handle_resource_id(handle: object) -> str:
    """Normalise a ``read_document`` handle into a bounded, safe audit resource_id."""
    raw = str(handle or "").strip()
    try:
        return str(UUID(raw))
    except ValueError:
        return "invalid_handle"


def _safe_tool_resource_id(name: str) -> str:
    """Bound an untrusted tool name before recording it as an audit resource_id."""
    cleaned = name.strip()
    return cleaned[:120] if cleaned else "unknown"


def _structured_tool_content(tool_name: str, result: ToolResult) -> dict[str, Any]:
    """Build a clean structured payload alongside text content for MCP clients."""
    if tool_name == "search_passages":
        return {
            "hit_count": result.hit_count,
            "passages": [
                {
                    "chunk_id": str(p.chunk_id),
                    "document_id": str(p.document_id),
                    "document_name": p.document_name,
                    "char_start": p.char_start,
                    "char_end": p.char_end,
                    "score": p.score,
                    "text": p.text,
                }
                for p in result.passages
            ],
        }
    if tool_name == "find_documents":
        return {
            "hit_count": result.hit_count,
            "document_ids": [str(d) for d in result.document_ids],
            "next_cursor": result.payload.get("next_cursor") if result.payload else None,
        }
    if tool_name == "read_document":
        payload = result.payload or {}
        return {
            "document_id": str(result.document_ids[0]) if result.document_ids else None,
            "hit_count": result.hit_count,
            "total_length": payload.get("total_length"),
            "returned_range": payload.get("returned_range"),
            "next_start": payload.get("next_start"),
            "passages": [
                {
                    "chunk_id": str(p.chunk_id),
                    "document_id": str(p.document_id),
                    "document_name": p.document_name,
                    "char_start": p.char_start,
                    "char_end": p.char_end,
                    "text": p.text,
                }
                for p in result.passages
            ],
        }
    if tool_name == "list_spaces":
        payload = result.payload or {}
        return {
            "hit_count": result.hit_count,
            "spaces": payload.get("spaces", []),
        }
    return {"hit_count": result.hit_count}


class LumenMcpServerService:
    """Orchestrates Streamable-HTTP MCP Server requests for one authenticated principal."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        principal: Principal,
        settings: Settings,
        retrieval: RetrievalService,
        audit: AuditSink,
        denials: PermissionDeniedContext,
    ) -> None:
        denials.assert_user(principal.tenant_id, principal.user_id)
        self._session = session
        self._principal = principal
        self._settings = settings
        self._retrieval = retrieval
        self._audit = audit
        self._denials = denials

    # --- public entrypoint --------------------------------------------------

    async def handle_raw_request(
        self,
        raw_bytes: bytes,
        *,
        protocol_header: str | None = None,
    ) -> McpResponse:
        """Decode raw HTTP body bytes and dispatch one MCP JSON-RPC 2.0 message.

        Enforces the deployment kill-switch before parsing untrusted bytes
        (fail-closed, audited), then returns a structured JSON-RPC Parse Error
        (-32700) on malformed UTF-8/JSON (INV-8).
        """
        if not self._settings.mcp_server_enabled:
            await self._denials.emit(
                resource_type="mcp_server",
                resource_id="/api/v1/mcp",
                attempted_action="mcp.request",
                reason="mcp_server_disabled",
            )
            raise ForbiddenError(
                "Lumen MCP server is disabled for this deployment.",
                code="mcp_server_disabled",
            )

        protocol_version = negotiate_protocol_version(protocol_header)
        try:
            raw_body: object = json.loads(raw_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return McpResponse(
                http_status=400,
                payload=jsonrpc_error(
                    None,
                    JSONRPC_PARSE_ERROR,
                    "Parse error: request body must be valid UTF-8 JSON.",
                ),
                protocol_version=protocol_version,
            )

        return await self.handle_request(raw_body, protocol_header=protocol_header)

    async def handle_request(
        self,
        raw_body: object,
        *,
        protocol_header: str | None = None,
    ) -> McpResponse:
        """Process one decoded JSON-RPC 2.0 MCP message.

        Enforces the deployment kill-switch first (fail-closed, audited), then
        validates the JSON-RPC envelope and dispatches supported MCP methods.
        """
        if not self._settings.mcp_server_enabled:
            await self._denials.emit(
                resource_type="mcp_server",
                resource_id="/api/v1/mcp",
                attempted_action="mcp.request",
                reason="mcp_server_disabled",
            )
            raise ForbiddenError(
                "Lumen MCP server is disabled for this deployment.",
                code="mcp_server_disabled",
            )

        protocol_version = negotiate_protocol_version(protocol_header)
        req, parse_error = parse_jsonrpc_request(raw_body)
        if parse_error is not None or req is None:
            return McpResponse(
                http_status=400,
                payload=parse_error,
                protocol_version=protocol_version,
            )

        if req.method == "initialize":
            return self._handle_initialize(req)

        if req.method == "notifications/initialized":
            if req.is_notification:
                return McpResponse(
                    http_status=202,
                    payload=None,
                    protocol_version=protocol_version,
                )
            return McpResponse(
                http_status=200,
                payload=jsonrpc_result(req.id, {}),
                protocol_version=protocol_version,
            )

        if req.method == "ping":
            return McpResponse(
                http_status=200,
                payload=jsonrpc_result(req.id, {}),
                protocol_version=protocol_version,
            )

        if req.method == "tools/list":
            return await self._handle_tools_list(req, protocol_version=protocol_version)

        if req.method == "tools/call":
            return await self._handle_tools_call(req, protocol_version=protocol_version)

        if req.is_notification:
            # Per JSON-RPC 2.0 §4.1, notifications do not receive a response body.
            return McpResponse(
                http_status=202,
                payload=None,
                protocol_version=protocol_version,
            )

        return McpResponse(
            http_status=200,
            payload=jsonrpc_error(
                req.id,
                JSONRPC_METHOD_NOT_FOUND,
                f"Method not found: {req.method}",
            ),
            protocol_version=protocol_version,
        )

    # --- MCP method handlers ------------------------------------------------

    def _handle_initialize(self, req: JsonRpcRequest) -> McpResponse:
        requested_version = req.params.get("protocolVersion")
        negotiated = negotiate_protocol_version(requested_version)
        return McpResponse(
            http_status=200,
            payload=jsonrpc_result(
                req.id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": _SERVER_NAME,
                        "version": self._settings.version,
                    },
                    "instructions": _SERVER_INSTRUCTIONS,
                },
            ),
            protocol_version=negotiated,
        )

    async def _handle_tools_list(
        self,
        req: JsonRpcRequest,
        *,
        protocol_version: str,
    ) -> McpResponse:
        effective_allowed = await self._effective_allowed_tools()
        catalog = self._tool_catalog()
        tools_payload = [
            {
                "name": catalog[name].name,
                "description": catalog[name].description,
                "inputSchema": catalog[name].json_schema,
                "annotations": dict(MCP_READ_ONLY_ANNOTATIONS),
            }
            for name in sorted(effective_allowed)
            if name in catalog
        ]
        return McpResponse(
            http_status=200,
            payload=jsonrpc_result(req.id, {"tools": tools_payload}),
            protocol_version=protocol_version,
        )

    async def _handle_tools_call(
        self,
        req: JsonRpcRequest,
        *,
        protocol_version: str,
    ) -> McpResponse:
        raw_name = req.params.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return McpResponse(
                http_status=200,
                payload=jsonrpc_error(
                    req.id,
                    JSONRPC_INVALID_PARAMS,
                    "Invalid params: 'name' must be a non-empty string.",
                ),
                protocol_version=protocol_version,
            )
        tool_name = raw_name.strip()

        raw_arguments = req.params.get("arguments")
        if raw_arguments is None:
            arguments: dict[str, Any] = {}
        elif isinstance(raw_arguments, dict) and all(isinstance(k, str) for k in raw_arguments):
            arguments = dict(raw_arguments)
        else:
            return McpResponse(
                http_status=200,
                payload=jsonrpc_error(
                    req.id,
                    JSONRPC_INVALID_PARAMS,
                    "Invalid params: 'arguments' must be a JSON object when provided.",
                ),
                protocol_version=protocol_version,
            )

        effective_allowed = await self._effective_allowed_tools()
        list_spaces_def = self._build_list_spaces_definition()
        runner = ToolRunner(
            allowed=effective_allowed,
            invocations=ToolInvocationRepository(self._session, self._principal.tenant_id),
            audit=self._audit,
            actor=AuditActor.user(self._principal.user_id),
            request_id=self._denials.request_id,
            source_ip=self._denials.source_ip,
            extra_tools={list_spaces_def.name: list_spaces_def},
        )
        context = ToolContext(
            principal=self._principal,
            retrieval=self._retrieval,
            allowed_tools=effective_allowed,
        )
        call_id = f"mcp-{uuid4().hex}"
        result = await runner.run(
            call=ToolCall(id=call_id, name=tool_name, arguments=arguments),
            context=context,
        )

        # (1) Unknown, write/non-read-only, or admin-disabled tool: refused + audited.
        if tool_name not in effective_allowed:
            reason = (
                "tool_not_permitted"
                if (tool_name in registered_names() or tool_name in MCP_SERVER_ALLOWED_TOOLS)
                else "unknown_tool"
            )
            await self._denials.emit(
                resource_type="mcp_tool",
                resource_id=_safe_tool_resource_id(tool_name),
                attempted_action="mcp.tools.call",
                reason=reason,
            )
            return McpResponse(
                http_status=200,
                payload=jsonrpc_error(
                    req.id,
                    JSONRPC_INVALID_PARAMS,
                    f"Tool {tool_name!r} is not permitted on this read-only MCP server.",
                    data={"error_code": result.error or ERROR_NOT_PERMITTED},
                ),
                protocol_version=protocol_version,
            )

        # (2) Missing, unauthorized, or cross-tenant document read (INV-1/INV-2).
        if tool_name == "read_document" and not result.ok and result.error == ERROR_NOT_FOUND:
            await self._denials.emit(
                resource_type="document",
                resource_id=_safe_handle_resource_id(arguments.get("handle")),
                attempted_action="mcp.read_document",
                reason="not_visible",
            )
            return McpResponse(
                http_status=200,
                payload=jsonrpc_result(
                    req.id,
                    {
                        "content": [{"type": "text", "text": result.content}],
                        "isError": True,
                        "structuredContent": {"error": "not_found", "status": 404},
                    },
                ),
                protocol_version=protocol_version,
            )

        # (3) Other contained tool errors (bad arguments, timeout, handler fault).
        if not result.ok:
            return McpResponse(
                http_status=200,
                payload=jsonrpc_result(
                    req.id,
                    {
                        "content": [{"type": "text", "text": result.content}],
                        "isError": True,
                        "structuredContent": {"error": result.error or "tool_error"},
                    },
                ),
                protocol_version=protocol_version,
            )

        # (4) Canonical INV-6 product audit events on successful reads/searches.
        if tool_name in {"search_passages", "find_documents"}:
            query_text = str(arguments.get("query") or "").strip()
            query_hash = _hash_query(query_text) if query_text else hash_args(arguments)
            await self._audit.emit(
                action=AuditAction.RETRIEVAL_QUERY,
                actor=AuditActor.user(self._principal.user_id),
                resource_type="mcp_tool",
                resource_id=query_hash,
                outcome=AuditOutcome.ALLOWED,
                request_id=self._denials.request_id,
                source_ip=self._denials.source_ip,
                metadata={
                    "surface": "mcp_server",
                    "tool": tool_name,
                    "query_hash": query_hash,
                    "hit_count": result.hit_count,
                    "document_ids": sorted(str(d) for d in result.document_ids),
                },
            )
        elif tool_name == "read_document" and result.document_ids:
            await self._audit.emit(
                action=AuditAction.DOCUMENT_VIEWED,
                actor=AuditActor.user(self._principal.user_id),
                resource_type="document",
                resource_id=str(result.document_ids[0]),
                outcome=AuditOutcome.ALLOWED,
                request_id=self._denials.request_id,
                source_ip=self._denials.source_ip,
                metadata={
                    "surface": "mcp_server",
                    "tool": "read_document",
                    "hit_count": result.hit_count,
                },
            )

        return McpResponse(
            http_status=200,
            payload=jsonrpc_result(
                req.id,
                {
                    "content": [{"type": "text", "text": result.content}],
                    "isError": False,
                    "structuredContent": _structured_tool_content(tool_name, result),
                },
            ),
            protocol_version=protocol_version,
        )

    # --- governed tool catalog & policy helpers -----------------------------

    async def _effective_allowed_tools(self) -> frozenset[str]:
        """Allowed T0 tools for this tenant, honoring admin ``enabled=False`` overrides."""
        policies = await TenantToolPolicyRepository(
            self._session, self._principal.tenant_id
        ).list_all()
        disabled = {p.tool_name for p in policies if not p.enabled}
        return MCP_SERVER_ALLOWED_TOOLS - disabled

    def _tool_catalog(self) -> dict[str, ToolDefinition]:
        """The four governed T0 read-only corpus tool definitions."""
        return {
            "search_passages": get_tool("search_passages"),
            "find_documents": get_tool("find_documents"),
            "read_document": get_tool("read_document"),
            "list_spaces": self._build_list_spaces_definition(),
        }

    def _build_list_spaces_definition(self) -> ToolDefinition:
        """Build the T0 read-only ``list_spaces`` tool scoped to this request."""
        session = self._session

        async def _list_spaces(args: dict[str, Any], ctx: ToolContext) -> ToolHandlerResult:
            raw_limit = args.get("limit")
            limit = (
                _LIST_SPACES_DEFAULT_LIMIT
                if raw_limit is None
                else max(1, min(_LIST_SPACES_MAX_LIMIT, int(raw_limit)))
            )
            tenant_id = ctx.principal.tenant_id
            user_id = ctx.principal.user_id
            group_ids = await GroupRepository(session, tenant_id).group_ids_for_user(user_id)
            _, granted_collections = await GrantRepository(session, tenant_id).granted_resource_ids(
                user_id, group_ids=group_ids
            )
            repo = CollectionRepository(session, tenant_id)
            spaces = await repo.list_accessible(
                user_id,
                granted_ids=sorted(granted_collections),
                limit=limit,
            )
            counts = await repo.count_documents_for([space.id for space in spaces])

            items: list[dict[str, Any]] = []
            lines: list[str] = []
            for space in spaces:
                doc_count = counts.get(space.id, 0)
                items.append(
                    {
                        "id": str(space.id),
                        "name": space.name,
                        "description": space.description,
                        "document_count": doc_count,
                    }
                )
                desc = f"\nDescription: {space.description}" if space.description else ""
                lines.append(f"[{space.id}] {space.name} ({doc_count} document(s)){desc}")

            content = (
                "\n\n".join(lines)
                if lines
                else "No accessible spaces (collections) were found for your account."
            )
            return ToolHandlerResult(
                source_document_ids=(),
                content=content,
                summary=f"{len(spaces)} spaces",
                hit_count=len(spaces),
                payload={"spaces": items},
            )

        return ToolDefinition(
            name="list_spaces",
            description=(
                "List the enterprise spaces (collections) you own or have been granted "
                "access to, along with their IDs and document counts. Pass a space ID "
                "in collection_ids to scope search_passages or find_documents."
            ),
            json_schema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": _LIST_SPACES_MAX_LIMIT,
                        "default": _LIST_SPACES_DEFAULT_LIMIT,
                        "description": (
                            "Maximum number of accessible spaces to return (1-100; default 50)."
                        ),
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
            handler=_list_spaces,
            risk_tier=RiskTier.T0,
            read_only=True,
            requires_approval=False,
            default_offered=False,
        )


__all__ = [
    "DEFAULT_MCP_PROTOCOL_VERSION",
    "LumenMcpServerService",
]
