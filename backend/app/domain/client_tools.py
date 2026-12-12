"""Pure domain types and policy helpers for client-executed desktop tools (ADR-0045).

Zero I/O, zero framework imports (backend/AGENTS.md: ``domain/`` is pure).
Carries the immutable wire-independent shapes shared by the realtime backplane,
``ClientToolBridge``, REST callback service, and ``ChatRuntime``:

* Monotonic policy strictness ladders (``local_approval_mode`` and
  ``local_sandbox_mode``, ADR-0045 §5.1–§5.2) with fail-closed validation.
* ``ClientCapabilities`` advertised per interactive desktop turn.
* ``PendingClientToolCall`` and ``ClientToolResultPayload`` persisted in Redis
  for stateless cross-replica correlation (ADR-0045 §4.4).
* Privacy guards rejecting raw absolute workstation paths in workspace labels
  and relative evidence paths.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

LocalApprovalMode = Literal["auto_approve", "confirm_writes", "confirm_all"]
LocalSandboxMode = Literal["workspace_scoped", "os_sandboxed", "container"]
ClientPlatform = Literal["windows", "macos", "linux"]
ClientToolState = Literal["pending", "running", "settled", "cancelled", "expired"]
SingleLaneKind = Literal["corpus", "web", "sql"]

APPROVAL_MODE_RANK: dict[LocalApprovalMode, int] = {
    "auto_approve": 0,
    "confirm_writes": 1,
    "confirm_all": 2,
}

SANDBOX_MODE_RANK: dict[LocalSandboxMode, int] = {
    "workspace_scoped": 0,
    "os_sandboxed": 1,
    "container": 2,
}

#: Single-lane subagent kinds that MUST NEVER receive ``execution_target="client"`` tools.
SINGLE_LANE_SUBAGENT_KINDS: frozenset[SingleLaneKind] = frozenset({"corpus", "web", "sql"})

#: Max bytes for a single ``POST .../tool-results/{call_id}`` callback body (512 KiB).
MAX_CLIENT_TOOL_RESULT_BYTES = 512 * 1024
#: Max bytes for a single ``POST .../tool-results/{call_id}/output`` chunk (64 KiB).
MAX_CLIENT_TOOL_OUTPUT_CHUNK_BYTES = 64 * 1024
#: Max cumulative output bytes per ``call_id`` (1 MiB).
MAX_CLIENT_TOOL_OUTPUT_TOTAL_BYTES = 1024 * 1024

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def is_safe_workspace_label(label: str) -> bool:
    """True iff ``label`` is a display basename, never an absolute workstation path."""
    stripped = label.strip()
    if not stripped or len(stripped) > 200:
        return False
    if stripped.startswith(("/", "\\", "~")):
        return False
    if _WINDOWS_DRIVE_RE.match(stripped):
        return False
    if "/" in stripped or "\\" in stripped:
        return False
    return stripped not in {".", ".."}


def is_safe_relative_path(path: str) -> bool:
    """True iff ``path`` is workspace-relative with no traversal or UNC/drive prefix."""
    stripped = path.strip()
    if not stripped or len(stripped) > 1024:
        return False
    if stripped.startswith(("/", "\\", "~")):
        return False
    if _WINDOWS_DRIVE_RE.match(stripped):
        return False
    parts = stripped.replace("\\", "/").split("/")
    return ".." not in parts


def max_approval_mode(*modes: LocalApprovalMode) -> LocalApprovalMode:
    """Monotonic strictness floor across approval modes (ADR-0045 §5.2)."""
    if not modes:
        return "auto_approve"
    best: LocalApprovalMode = "auto_approve"
    for mode in modes:
        if mode not in APPROVAL_MODE_RANK:
            raise ValueError(f"Unknown local_approval_mode: {mode!r}")
        if APPROVAL_MODE_RANK[mode] > APPROVAL_MODE_RANK[best]:
            best = mode
    return best


def max_sandbox_mode(*modes: LocalSandboxMode) -> LocalSandboxMode:
    """Monotonic strictness floor across sandbox modes (ADR-0045 §5.2)."""
    if not modes:
        return "workspace_scoped"
    best: LocalSandboxMode = "workspace_scoped"
    for mode in modes:
        if mode not in SANDBOX_MODE_RANK:
            raise ValueError(f"Unknown local_sandbox_mode: {mode!r}")
        if SANDBOX_MODE_RANK[mode] > SANDBOX_MODE_RANK[best]:
            best = mode
    return best


def sandbox_mode_satisfies(
    applied: LocalSandboxMode,
    required: LocalSandboxMode,
) -> bool:
    """True iff ``applied`` is at least as strict as ``required`` (no silent downgrade)."""
    return SANDBOX_MODE_RANK[applied] >= SANDBOX_MODE_RANK[required]


@dataclass(frozen=True, slots=True)
class WorkspaceRootInfo:
    """Opaque workspace root advertised by the desktop client (never an OS path)."""

    id: str
    label: str
    read_only: bool = False

    def __post_init__(self) -> None:
        if not self.id or not self.id.strip():
            raise ValueError("Workspace root requires a non-empty id.")
        if not is_safe_workspace_label(self.label):
            raise ValueError("Workspace root label must be a basename, not an OS path.")


@dataclass(frozen=True, slots=True)
class ClientCapabilities:
    """Per-turn capabilities advertised by an interactive desktop client (ADR-0045 §4.3)."""

    device_id: str
    advertised_tools: frozenset[str]
    platform: ClientPlatform | None = None
    mounted_workspace_labels: tuple[str, ...] = ()
    workspace_roots: tuple[WorkspaceRootInfo, ...] = ()
    local_approval_mode: LocalApprovalMode = "auto_approve"
    local_sandbox_mode: LocalSandboxMode = "workspace_scoped"
    client_surface: Literal["desktop"] = "desktop"
    protocol_version: int = 1

    def __post_init__(self) -> None:
        if not self.device_id or not self.device_id.strip():
            raise ValueError("client_capabilities requires a non-empty device_id.")
        if self.local_approval_mode not in APPROVAL_MODE_RANK:
            raise ValueError(f"Unknown local_approval_mode: {self.local_approval_mode!r}")
        if self.local_sandbox_mode not in SANDBOX_MODE_RANK:
            raise ValueError(f"Unknown local_sandbox_mode: {self.local_sandbox_mode!r}")
        for label in self.mounted_workspace_labels:
            if not is_safe_workspace_label(label):
                raise ValueError(
                    "mounted_workspace_labels must contain display basenames, not OS paths."
                )

    def label_for_workspace(self, workspace_root_id: str) -> str:
        """Resolve a display label for ``workspace_root_id`` (never an OS path)."""
        for root in self.workspace_roots:
            if root.id == workspace_root_id:
                return root.label
        if len(self.mounted_workspace_labels) == 1:
            return self.mounted_workspace_labels[0]
        if is_safe_workspace_label(workspace_root_id):
            return workspace_root_id
        return "workspace"


@dataclass(frozen=True, slots=True)
class PendingClientToolCall:
    """Authoritative server correlation record for an in-flight client tool call."""

    stream_id: str
    call_id: str
    run_id: str
    owner_id: UUID
    tenant_id: UUID
    tool_name: str
    args_hash: str
    device_id: str
    workspace_root_id: str | None
    approval_mode_effective: LocalApprovalMode
    sandbox_mode_effective: LocalSandboxMode
    deadline_epoch_ms: int
    state: ClientToolState = "running"
    invoked_event_id: UUID | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stream_id": self.stream_id,
            "call_id": self.call_id,
            "run_id": self.run_id,
            "owner_id": str(self.owner_id),
            "tenant_id": str(self.tenant_id),
            "tool_name": self.tool_name,
            "args_hash": self.args_hash,
            "device_id": self.device_id,
            "workspace_root_id": self.workspace_root_id,
            "approval_mode_effective": self.approval_mode_effective,
            "sandbox_mode_effective": self.sandbox_mode_effective,
            "deadline_epoch_ms": self.deadline_epoch_ms,
            "state": self.state,
            "invoked_event_id": str(self.invoked_event_id) if self.invoked_event_id else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingClientToolCall:
        raw_invoked = data.get("invoked_event_id")
        return cls(
            stream_id=str(data["stream_id"]),
            call_id=str(data["call_id"]),
            run_id=str(data["run_id"]),
            owner_id=UUID(str(data["owner_id"])),
            tenant_id=UUID(str(data["tenant_id"])),
            tool_name=str(data["tool_name"]),
            args_hash=str(data["args_hash"]),
            device_id=str(data["device_id"]),
            workspace_root_id=(
                str(data["workspace_root_id"])
                if data.get("workspace_root_id") is not None
                else None
            ),
            approval_mode_effective=data["approval_mode_effective"],
            sandbox_mode_effective=data["sandbox_mode_effective"],
            deadline_epoch_ms=int(data["deadline_epoch_ms"]),
            state=data["state"],
            invoked_event_id=UUID(str(raw_invoked)) if raw_invoked else None,
        )


@dataclass(frozen=True, slots=True)
class LocalEvidenceItem:
    """One local file excerpt reported by a verified ``local.fs.read`` / ``search`` call."""

    workspace_root_id: str
    relative_path: str
    line_start: int
    line_end: int
    content_sha256: str
    snippet: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_root_id": self.workspace_root_id,
            "relative_path": self.relative_path,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "content_sha256": self.content_sha256,
            "snippet": self.snippet,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LocalEvidenceItem:
        return cls(
            workspace_root_id=str(data["workspace_root_id"]),
            relative_path=str(data["relative_path"]),
            line_start=int(data["line_start"]),
            line_end=int(data["line_end"]),
            content_sha256=str(data["content_sha256"]),
            snippet=str(data["snippet"]),
        )


@dataclass(frozen=True, slots=True)
class ClientToolExecutionMeta:
    """Host-reported execution metadata for audit attribution (content-free)."""

    approval_mode_applied: LocalApprovalMode | None = None
    sandbox_mode_applied: LocalSandboxMode | None = None
    exit_code: int | None = None
    undo_token: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_mode_applied": self.approval_mode_applied,
            "sandbox_mode_applied": self.sandbox_mode_applied,
            "exit_code": self.exit_code,
            "undo_token": self.undo_token,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ClientToolExecutionMeta | None:
        if data is None:
            return None
        return cls(
            approval_mode_applied=data.get("approval_mode_applied"),
            sandbox_mode_applied=data.get("sandbox_mode_applied"),
            exit_code=int(data["exit_code"]) if data.get("exit_code") is not None else None,
            undo_token=str(data["undo_token"]) if data.get("undo_token") is not None else None,
        )


@dataclass(frozen=True, slots=True)
class ClientToolResultPayload:
    """Validated result posted by the desktop host to ``POST .../tool-results/{call_id}``."""

    ok: bool
    args_hash: str
    result: Any = None
    local_evidence: tuple[LocalEvidenceItem, ...] = ()
    error_code: str | None = None
    error_message: str | None = None
    duration_ms: int = 0
    truncated: bool = False
    execution_meta: ClientToolExecutionMeta | None = None

    def digest(self) -> str:
        """Stable SHA-256 over the canonical result payload."""
        canonical = json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "args_hash": self.args_hash,
            "result": self.result,
            "local_evidence": [item.to_dict() for item in self.local_evidence],
            "error_code": self.error_code,
            "error_message": self.error_message,
            "duration_ms": self.duration_ms,
            "truncated": self.truncated,
            "execution_meta": (
                self.execution_meta.to_dict() if self.execution_meta is not None else None
            ),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ClientToolResultPayload:
        raw_evidence = data.get("local_evidence") or []
        return cls(
            ok=bool(data["ok"]),
            args_hash=str(data["args_hash"]),
            result=data.get("result"),
            local_evidence=tuple(
                LocalEvidenceItem.from_dict(item) for item in raw_evidence if isinstance(item, dict)
            ),
            error_code=str(data["error_code"]) if data.get("error_code") is not None else None,
            error_message=(
                str(data["error_message"]) if data.get("error_message") is not None else None
            ),
            duration_ms=int(data.get("duration_ms") or 0),
            truncated=bool(data.get("truncated", False)),
            execution_meta=ClientToolExecutionMeta.from_dict(data.get("execution_meta")),
        )


__all__ = [
    "APPROVAL_MODE_RANK",
    "ClientCapabilities",
    "ClientPlatform",
    "ClientToolExecutionMeta",
    "ClientToolResultPayload",
    "ClientToolState",
    "LocalApprovalMode",
    "LocalEvidenceItem",
    "LocalSandboxMode",
    "MAX_CLIENT_TOOL_OUTPUT_CHUNK_BYTES",
    "MAX_CLIENT_TOOL_OUTPUT_TOTAL_BYTES",
    "MAX_CLIENT_TOOL_RESULT_BYTES",
    "PendingClientToolCall",
    "SANDBOX_MODE_RANK",
    "SINGLE_LANE_SUBAGENT_KINDS",
    "SingleLaneKind",
    "WorkspaceRootInfo",
    "is_safe_relative_path",
    "is_safe_workspace_label",
    "max_approval_mode",
    "max_sandbox_mode",
    "sandbox_mode_satisfies",
]
