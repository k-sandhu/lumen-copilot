"""Built-in client-executed workstation tool definitions (ADR-0045 §6.1, issue #1118).

Registers the six typed schemas for the native desktop host's local tools:

* Read-only (``T0``, ``read_only=True``, ``requires_approval=False``):
  ``local.fs.list``, ``local.fs.search``, ``local.fs.read``
* Mutating / execution (``T2``, ``read_only=False``, ``requires_approval=True``):
  ``local.fs.write``, ``local.fs.patch``, ``local.exec``

All six declare ``execution_target="client"`` and ``default_offered=False`` so they
NEVER appear in ad-hoc web chat, headless Celery runs, Assistant Test previews, or
single-lane subagents (``corpus`` / ``web`` / ``sql``). Their static handlers fail
closed with ``tool_not_permitted``; during an interactive desktop turn,
:class:`~app.services.tools.client_bridge.ClientToolBridge` builds per-run bound
copies passed via ``ToolRunner(..., extra_tools=...)`` that dispatch over the stream
backplane and await the correlated REST callback.
"""

from __future__ import annotations

from typing import Any

from app.domain.tools import ERROR_NOT_PERMITTED, RiskTier, ToolHandlerResult
from app.services.tools.types import ToolContext, ToolDefinition

LOCAL_FS_LIST = "local.fs.list"
LOCAL_FS_SEARCH = "local.fs.search"
LOCAL_FS_READ = "local.fs.read"
LOCAL_FS_WRITE = "local.fs.write"
LOCAL_FS_PATCH = "local.fs.patch"
LOCAL_EXEC = "local.exec"

LOCAL_READ_TOOL_NAMES: frozenset[str] = frozenset({LOCAL_FS_LIST, LOCAL_FS_SEARCH, LOCAL_FS_READ})
LOCAL_WRITE_TOOL_NAMES: frozenset[str] = frozenset({LOCAL_FS_WRITE, LOCAL_FS_PATCH, LOCAL_EXEC})
LOCAL_TOOL_NAMES: frozenset[str] = LOCAL_READ_TOOL_NAMES | LOCAL_WRITE_TOOL_NAMES
LOCAL_EVIDENCE_TOOL_NAMES: frozenset[str] = frozenset({LOCAL_FS_READ, LOCAL_FS_SEARCH})

LOCAL_TOOL_PREFIX = "local."
LOCAL_MCP_TOOL_PREFIX = "local_mcp:"


def is_client_tool_name(name: str) -> bool:
    """True iff ``name`` belongs to the client-executed ``local.*`` or ``local_mcp:*`` space."""
    return name in LOCAL_TOOL_NAMES or name.startswith(LOCAL_MCP_TOOL_PREFIX)


async def _unbound_client_tool_handler(args: dict[str, Any], ctx: ToolContext) -> ToolHandlerResult:
    """Fail-closed static handler if a client tool is ever reached without a bridge."""
    del args, ctx
    return ToolHandlerResult(
        content=(
            "This local workstation tool is only available during an interactive "
            "desktop session that advertises it."
        ),
        ok=False,
        error=ERROR_NOT_PERMITTED,
        summary="client tool unavailable",
    )


TOOLS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name=LOCAL_FS_LIST,
        description=(
            "List files and directories inside a mounted local workspace root on the "
            "user's desktop. Capped at 500 entries, ignores .git/objects and node_modules "
            "by default, and never follows symlinks outside the workspace root."
        ),
        json_schema={
            "type": "object",
            "properties": {
                "workspace_root_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Opaque id of the mounted local workspace root.",
                },
                "relative_path": {
                    "type": "string",
                    "maxLength": 1024,
                    "default": ".",
                    "description": (
                        "Workspace-relative directory path to list (defaults to '.' for root)."
                    ),
                },
                "max_entries": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "default": 200,
                    "description": "Maximum number of entries to return (1-500, default 200).",
                },
                "recursive": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Whether to traverse subdirectories recursively (default false)."
                    ),
                },
            },
            "required": ["workspace_root_id"],
            "additionalProperties": False,
        },
        handler=_unbound_client_tool_handler,
        risk_tier=RiskTier.T0,
        requires_approval=False,
        read_only=True,
        timeout_seconds=30.0,
        default_offered=False,
        execution_target="client",
    ),
    ToolDefinition(
        name=LOCAL_FS_SEARCH,
        description=(
            "Search text across files inside a mounted local workspace root on the "
            "user's desktop. Respects .gitignore, skips binaries and sensitive credential "
            "files, and returns bounded line matches with content hashes for L# citations."
        ),
        json_schema={
            "type": "object",
            "properties": {
                "workspace_root_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Opaque id of the mounted local workspace root.",
                },
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 500,
                    "description": (
                        "Literal or pattern search query to match within workspace files."
                    ),
                },
                "glob": {
                    "type": "string",
                    "maxLength": 200,
                    "description": "Optional filename glob filter (e.g. '*.py' or 'src/**/*.ts').",
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 30,
                    "description": "Maximum number of matches to return (1-100, default 30).",
                },
                "case_sensitive": {
                    "type": "boolean",
                    "default": False,
                    "description": "Whether the search is case-sensitive (default false).",
                },
            },
            "required": ["workspace_root_id", "query"],
            "additionalProperties": False,
        },
        handler=_unbound_client_tool_handler,
        risk_tier=RiskTier.T0,
        requires_approval=False,
        read_only=True,
        timeout_seconds=30.0,
        default_offered=False,
        execution_target="client",
    ),
    ToolDefinition(
        name=LOCAL_FS_READ,
        description=(
            "Read a bounded line or byte slice of a text file inside a mounted local "
            "workspace root on the user's desktop (max 128 KiB per call). Returns line "
            "spans and content SHA-256 for server-minted L# citations."
        ),
        json_schema={
            "type": "object",
            "properties": {
                "workspace_root_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Opaque id of the mounted local workspace root.",
                },
                "relative_path": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 1024,
                    "description": "Workspace-relative path of the file to read.",
                },
                "line_start": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional 1-based starting line number.",
                },
                "line_end": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional 1-based inclusive ending line number.",
                },
                "max_bytes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 131072,
                    "default": 65536,
                    "description": "Maximum bytes to read (1-131072, default 65536).",
                },
            },
            "required": ["workspace_root_id", "relative_path"],
            "additionalProperties": False,
        },
        handler=_unbound_client_tool_handler,
        risk_tier=RiskTier.T0,
        requires_approval=False,
        read_only=True,
        timeout_seconds=30.0,
        default_offered=False,
        execution_target="client",
    ),
    ToolDefinition(
        name=LOCAL_FS_WRITE,
        description=(
            "Atomically write or create a file inside a writable mounted local workspace "
            "root on the user's desktop, saving a pre-write backup for 1-click Undo."
        ),
        json_schema={
            "type": "object",
            "properties": {
                "workspace_root_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Opaque id of the writable mounted local workspace root.",
                },
                "relative_path": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 1024,
                    "description": "Workspace-relative target file path to write.",
                },
                "content": {
                    "type": "string",
                    "description": "Full UTF-8 text content to write to the file.",
                },
                "create_dirs": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "Create missing parent directories inside the workspace (default true)."
                    ),
                },
            },
            "required": ["workspace_root_id", "relative_path", "content"],
            "additionalProperties": False,
        },
        handler=_unbound_client_tool_handler,
        risk_tier=RiskTier.T2,
        requires_approval=True,
        read_only=False,
        timeout_seconds=30.0,
        default_offered=False,
        execution_target="client",
    ),
    ToolDefinition(
        name=LOCAL_FS_PATCH,
        description=(
            "Apply a targeted search-and-replace edit to an existing file inside a "
            "writable mounted local workspace root, with optional expected_sha256 "
            "optimistic concurrency check and 1-click Undo snapshot."
        ),
        json_schema={
            "type": "object",
            "properties": {
                "workspace_root_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Opaque id of the writable mounted local workspace root.",
                },
                "relative_path": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 1024,
                    "description": "Workspace-relative path of the file to patch.",
                },
                "search": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Exact existing text substring to replace.",
                },
                "replace": {
                    "type": "string",
                    "description": "Replacement text to substitute for the matched substring.",
                },
                "expected_sha256": {
                    "type": "string",
                    "minLength": 64,
                    "maxLength": 64,
                    "description": "Optional SHA-256 hex digest of the file before patching.",
                },
                "replace_all": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Replace all occurrences instead of requiring a unique match "
                        "(default false)."
                    ),
                },
            },
            "required": ["workspace_root_id", "relative_path", "search", "replace"],
            "additionalProperties": False,
        },
        handler=_unbound_client_tool_handler,
        risk_tier=RiskTier.T2,
        requires_approval=True,
        read_only=False,
        timeout_seconds=30.0,
        default_offered=False,
        execution_target="client",
    ),
    ToolDefinition(
        name=LOCAL_EXEC,
        description=(
            "Execute a bounded command (explicit argv array) anchored inside a mounted "
            "local workspace root on the user's desktop, governed by the effective "
            "sandbox mode with live stdout/stderr streaming and process-tree kill on Stop."
        ),
        json_schema={
            "type": "object",
            "properties": {
                "workspace_root_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Opaque id of the mounted local workspace root.",
                },
                "argv": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 64,
                    "items": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 4096,
                        "description": "One command executable or argument token.",
                    },
                    "description": (
                        "Explicit command executable and argument list (no implicit shell)."
                    ),
                },
                "cwd_relative": {
                    "type": "string",
                    "maxLength": 1024,
                    "default": ".",
                    "description": "Workspace-relative working directory (default '.').",
                },
                "timeout_ms": {
                    "type": "integer",
                    "minimum": 1000,
                    "maximum": 300000,
                    "default": 120000,
                    "description": (
                        "Command wall-clock timeout in milliseconds (1000-300000, default 120000)."
                    ),
                },
                "stream_output": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "Stream stdout/stderr chunks live over the chat stream (default true)."
                    ),
                },
            },
            "required": ["workspace_root_id", "argv"],
            "additionalProperties": False,
        },
        handler=_unbound_client_tool_handler,
        risk_tier=RiskTier.T2,
        requires_approval=True,
        read_only=False,
        timeout_seconds=120.0,
        default_offered=False,
        execution_target="client",
    ),
)

LOCAL_TOOL_DEFINITIONS: dict[str, ToolDefinition] = {defn.name: defn for defn in TOOLS}

__all__ = [
    "LOCAL_EVIDENCE_TOOL_NAMES",
    "LOCAL_EXEC",
    "LOCAL_FS_LIST",
    "LOCAL_FS_PATCH",
    "LOCAL_FS_READ",
    "LOCAL_FS_SEARCH",
    "LOCAL_FS_WRITE",
    "LOCAL_MCP_TOOL_PREFIX",
    "LOCAL_READ_TOOL_NAMES",
    "LOCAL_TOOL_DEFINITIONS",
    "LOCAL_TOOL_NAMES",
    "LOCAL_TOOL_PREFIX",
    "LOCAL_WRITE_TOOL_NAMES",
    "TOOLS",
    "is_client_tool_name",
]
