//! Governed local filesystem tools (`local.fs.*`) with canonical workspace containment,
//! optimistic SHA-256 concurrency guards, unified diff previews, configurable approval
//! gating (`AutoApprove` default per ADR-0045 sponsor directive; `ConfirmWrites` /
//! `ConfirmAll` host-attested confirmation), atomic temp+rename writes, and 1-click Undo.
//!
//! Security invariants enforced on every call (ADR-0045 §5, §6.1, §8, §10):
//! - Workspace containment & mandatory sensitive-path denylist via `crate::workspace`.
//! - Monotonic approval posture via `MdmPolicy::resolve_effective_posture`.
//! - Canonical SHA-256 `args_hash` bound to single-use Rust-attested `ApprovalStore` tokens.
//! - Content-free error codes aligned with ADR-0045 §10 (`path_traversal`, `workspace_escape`,
//!   `sensitive_path_denied`, `read_only_workspace`).

use std::collections::{BTreeMap, HashMap, VecDeque};
use std::fs::{self, File, OpenOptions};
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::Mutex;

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use thiserror::Error;
use uuid::Uuid;

use crate::config::{LocalApprovalMode, MdmPolicy, MountedWorkspace, ServerProfile};
use crate::workspace::{resolve_within_workspace, PathCheckOptions, WorkspaceError};

/// Default entry cap for `local.fs.list`.
pub const DEFAULT_LIST_LIMIT: usize = 200;
/// Hard entry cap for `local.fs.list` (ADR-0045 §6.1).
pub const MAX_LIST_LIMIT: usize = 500;
/// Default recursion depth for `local.fs.list`.
pub const DEFAULT_LIST_MAX_DEPTH: usize = 4;
/// Hard recursion depth for `local.fs.list`.
pub const MAX_LIST_MAX_DEPTH: usize = 16;

/// Default match cap for `local.fs.search`.
pub const DEFAULT_SEARCH_MAX_MATCHES: usize = 100;
/// Hard match cap for `local.fs.search`.
pub const MAX_SEARCH_MAX_MATCHES: usize = 500;
/// Maximum file size scanned during `local.fs.search` (1 MiB).
pub const MAX_SEARCH_FILE_BYTES: u64 = 1024 * 1024;
/// Maximum characters included in each search match snippet.
pub const MAX_SEARCH_LINE_CHARS: usize = 300;

/// Default and hard cap for bytes returned per `local.fs.read` call (128 KiB, ADR-0045 §6.1).
pub const DEFAULT_READ_MAX_BYTES: usize = 128 * 1024;
pub const HARD_READ_MAX_BYTES: usize = 128 * 1024;
/// Hard source file size limit for `local.fs.read` to protect host memory/latency (32 MiB).
pub const MAX_READ_SOURCE_FILE_BYTES: u64 = 32 * 1024 * 1024;

/// Maximum payload size for a single `local.fs.write` or `local.fs.patch` (4 MiB).
pub const MAX_WRITE_BYTES: usize = 4 * 1024 * 1024;

/// Prefix byte window inspected for NUL bytes / invalid UTF-8 binary detection.
pub const BINARY_PROBE_BYTES: usize = 8192;

/// Maximum pre-edit snapshots retained in the in-app LRU/FIFO Undo stack.
pub const MAX_UNDO_ENTRIES: usize = 100;

/// Maximum pending/approved challenges retained in `ApprovalStore`.
const MAX_APPROVAL_ENTRIES: usize = 256;

/// Maximum LCS matrix cells before falling back to single-hunk diff for huge rewrites.
const MAX_LCS_CELLS: usize = 2_000_000;

/// Typed errors emitted by governed local filesystem tools.
#[derive(Debug, Error, PartialEq, Eq)]
pub enum FsToolError {
    #[error("local_execution_disabled: {0}")]
    LocalExecutionDisabled(String),
    #[error("workspace_not_found: {0}")]
    WorkspaceNotFound(String),
    #[error("{0}")]
    Workspace(#[from] WorkspaceError),
    #[error("not_found: {0}")]
    NotFound(String),
    #[error("not_a_directory: {0}")]
    NotADirectory(String),
    #[error("not_a_file: {0}")]
    NotAFile(String),
    #[error("binary_file_rejected: {0}")]
    BinaryFileRejected(String),
    #[error("size_limit_exceeded: {0}")]
    SizeLimitExceeded(String),
    #[error("invalid_argument: {0}")]
    InvalidArgument(String),
    #[error("conflict: {0}")]
    Conflict(String),
    #[error("patch_failed: {0}")]
    PatchFailed(String),
    #[error("approval_invalid: {0}")]
    ApprovalInvalid(String),
    #[error("undo_not_found: {0}")]
    UndoNotFound(String),
    #[error("io_error: {0}")]
    Io(String),
}

impl FsToolError {
    pub const fn code(&self) -> &'static str {
        match self {
            Self::LocalExecutionDisabled(_) => "local_execution_disabled",
            Self::WorkspaceNotFound(_) => "workspace_not_found",
            Self::Workspace(e) => e.code(),
            Self::NotFound(_) => "not_found",
            Self::NotADirectory(_) => "not_a_directory",
            Self::NotAFile(_) => "not_a_file",
            Self::BinaryFileRejected(_) => "binary_file_rejected",
            Self::SizeLimitExceeded(_) => "size_limit_exceeded",
            Self::InvalidArgument(_) => "invalid_argument",
            Self::Conflict(_) => "conflict",
            Self::PatchFailed(_) => "patch_failed",
            Self::ApprovalInvalid(_) => "approval_invalid",
            Self::UndoNotFound(_) => "undo_not_found",
            Self::Io(_) => "io_error",
        }
    }
}

/// Effective workspace and policy context resolved from `ServerProfile` + `MdmPolicy`.
#[derive(Debug, Clone)]
pub struct FsPolicyContext {
    pub workspace: MountedWorkspace,
    pub approval_mode: LocalApprovalMode,
    pub local_execution_allowed: bool,
    pub app_data_dir: Option<PathBuf>,
    pub extra_denied_globs: Vec<String>,
}

impl FsPolicyContext {
    /// Resolves workspace + monotonically clamped effective posture for a local FS call.
    pub fn from_profile(
        profile: &ServerProfile,
        mdm: &MdmPolicy,
        workspace_id: &str,
        app_data_dir: Option<PathBuf>,
        session_approval: Option<LocalApprovalMode>,
        tenant_approval_floor: Option<LocalApprovalMode>,
    ) -> Result<Self, FsToolError> {
        let posture = mdm.resolve_effective_posture(
            profile,
            session_approval,
            None,
            tenant_approval_floor,
            None,
        );
        if !posture.local_execution_allowed {
            return Err(FsToolError::LocalExecutionDisabled(
                "local execution is disabled by enterprise MDM policy".to_string(),
            ));
        }

        let workspace = profile
            .mounted_workspaces
            .iter()
            .find(|w| w.id == workspace_id)
            .cloned()
            .ok_or_else(|| {
                FsToolError::WorkspaceNotFound(format!("workspace '{workspace_id}' is not mounted"))
            })?;

        Ok(Self {
            workspace,
            approval_mode: posture.effective_approval_mode,
            local_execution_allowed: posture.local_execution_allowed,
            app_data_dir,
            extra_denied_globs: mdm.denied_path_globs.clone(),
        })
    }

    fn path_options(&self, require_writable: bool) -> PathCheckOptions {
        PathCheckOptions {
            workspace_read_only: self.workspace.read_only,
            require_writable,
            allow_dotenv: self.workspace.allow_dotenv,
            app_data_dir: self.app_data_dir.clone(),
            extra_denied_globs: self.extra_denied_globs.clone(),
        }
    }
}

/// Single-use Rust-attested approval token bound to an exact canonical `args_hash`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LocalApprovalToken {
    pub approval_id: String,
    pub args_hash: String,
}

/// Typed approval gate response returned when effective posture requires confirmation
/// (`ConfirmWrites` for write/patch, `ConfirmAll` for all local FS tools).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ApprovalRequired {
    pub approval_id: String,
    pub tool: String,
    pub workspace_id: String,
    pub canonical_path: String,
    pub relative_path: String,
    pub unified_diff: Option<String>,
    pub args_hash: String,
    pub approval_mode: LocalApprovalMode,
}

/// Outcome envelope returned by all governed `local.fs.*` tools.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum FsToolOutcome<T> {
    Completed(T),
    ApprovalRequired(ApprovalRequired),
}

#[derive(Debug, Clone)]
struct PendingApproval {
    tool: String,
    args_hash: String,
    approved: bool,
    seq: u64,
}

/// Rust host-owned store tracking pending approval challenges and single-use confirmed tokens.
///
/// Prevents compromised WebView JS from forging approvals (ADR-0045 N-4) and rejects
/// tampered arguments via canonical `args_hash` binding (ADR-0045 N-5).
#[derive(Debug, Default)]
pub struct ApprovalStore {
    inner: Mutex<ApprovalStoreInner>,
}

#[derive(Debug, Default)]
struct ApprovalStoreInner {
    next_seq: u64,
    entries: HashMap<String, PendingApproval>,
}

/// Parameters used to register a pending host-attested approval challenge.
#[derive(Debug, Clone)]
pub struct ApprovalChallengeRequest<'a> {
    pub tool: &'a str,
    pub workspace_id: &'a str,
    pub canonical_path: &'a Path,
    pub relative_path: &'a str,
    pub unified_diff: Option<String>,
    pub args_hash: String,
    pub approval_mode: LocalApprovalMode,
}

impl ApprovalStore {
    pub fn new() -> Self {
        Self::default()
    }

    /// Registers a new unapproved challenge for a gated tool invocation.
    pub fn register_challenge(
        &self,
        req: ApprovalChallengeRequest<'_>,
    ) -> Result<ApprovalRequired, FsToolError> {
        let mut guard = self
            .inner
            .lock()
            .map_err(|_| FsToolError::Io("approval store lock poisoned".to_string()))?;

        if guard.entries.len() >= MAX_APPROVAL_ENTRIES {
            if let Some(oldest_key) = guard
                .entries
                .iter()
                .min_by_key(|(_, v)| v.seq)
                .map(|(k, _)| k.clone())
            {
                guard.entries.remove(&oldest_key);
            }
        }

        guard.next_seq += 1;
        let seq = guard.next_seq;
        let approval_id = format!("apr_{}", Uuid::new_v4().simple());

        guard.entries.insert(
            approval_id.clone(),
            PendingApproval {
                tool: req.tool.to_string(),
                args_hash: req.args_hash.clone(),
                approved: false,
                seq,
            },
        );

        Ok(ApprovalRequired {
            approval_id,
            tool: req.tool.to_string(),
            workspace_id: req.workspace_id.to_string(),
            canonical_path: req.canonical_path.to_string_lossy().to_string(),
            relative_path: req.relative_path.to_string(),
            unified_diff: req.unified_diff,
            args_hash: req.args_hash,
            approval_mode: req.approval_mode,
        })
    }

    /// Host-side attestation confirming a previously registered challenge for the exact
    /// `args_hash`. Returns the single-use `LocalApprovalToken` to replay with the tool call.
    pub fn approve(
        &self,
        approval_id: &str,
        args_hash: &str,
    ) -> Result<LocalApprovalToken, FsToolError> {
        let mut guard = self
            .inner
            .lock()
            .map_err(|_| FsToolError::Io("approval store lock poisoned".to_string()))?;

        let entry = guard.entries.get_mut(approval_id).ok_or_else(|| {
            FsToolError::ApprovalInvalid(format!("unknown approval_id '{approval_id}'"))
        })?;
        if entry.args_hash != args_hash {
            return Err(FsToolError::ApprovalInvalid(
                "args_hash mismatch while confirming approval".to_string(),
            ));
        }
        entry.approved = true;

        Ok(LocalApprovalToken {
            approval_id: approval_id.to_string(),
            args_hash: args_hash.to_string(),
        })
    }

    /// Cancels/denies a pending approval challenge.
    pub fn deny(&self, approval_id: &str) -> Result<bool, FsToolError> {
        let mut guard = self
            .inner
            .lock()
            .map_err(|_| FsToolError::Io("approval store lock poisoned".to_string()))?;
        Ok(guard.entries.remove(approval_id).is_some())
    }

    /// Verifies and consumes a single-use approval token against the tool and canonical `args_hash`.
    pub fn verify_and_consume(
        &self,
        token: &LocalApprovalToken,
        expected_tool: &str,
        expected_args_hash: &str,
    ) -> Result<(), FsToolError> {
        if token.args_hash != expected_args_hash {
            return Err(FsToolError::ApprovalInvalid(
                "approval token args_hash does not match canonical request arguments".to_string(),
            ));
        }

        let mut guard = self
            .inner
            .lock()
            .map_err(|_| FsToolError::Io("approval store lock poisoned".to_string()))?;

        let entry = guard.entries.get(&token.approval_id).ok_or_else(|| {
            FsToolError::ApprovalInvalid(
                "unknown, forged, or already-consumed approval token".to_string(),
            )
        })?;

        if !entry.approved {
            return Err(FsToolError::ApprovalInvalid(
                "approval challenge has not been confirmed by host".to_string(),
            ));
        }
        if entry.tool != expected_tool || entry.args_hash != expected_args_hash {
            return Err(FsToolError::ApprovalInvalid(
                "approval token does not match requested tool or arguments".to_string(),
            ));
        }

        guard.entries.remove(&token.approval_id);
        Ok(())
    }
}

/// Privacy-safe metadata describing a saved pre-edit Undo snapshot.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct UndoSnapshotMeta {
    pub undo_token: String,
    pub workspace_id: String,
    pub relative_path: String,
    pub existed_before: bool,
    pub previous_sha256: Option<String>,
    pub written_sha256: String,
}

#[derive(Debug, Clone)]
struct UndoEntry {
    undo_token: String,
    workspace_id: String,
    relative_path: String,
    existed_before: bool,
    previous_bytes: Option<Vec<u8>>,
    previous_sha256: Option<String>,
    written_sha256: String,
}

/// Bounded in-app Undo stack capturing pre-edit snapshots for 1-click Undo.
#[derive(Debug, Default)]
pub struct UndoStore {
    entries: Mutex<VecDeque<UndoEntry>>,
}

impl UndoStore {
    pub fn new() -> Self {
        Self::default()
    }

    fn push_snapshot(
        &self,
        workspace_id: &str,
        relative_path: &str,
        existed_before: bool,
        previous_bytes: Option<Vec<u8>>,
        previous_sha256: Option<String>,
        written_sha256: String,
    ) -> Result<String, FsToolError> {
        let mut guard = self
            .entries
            .lock()
            .map_err(|_| FsToolError::Io("undo store lock poisoned".to_string()))?;

        while guard.len() >= MAX_UNDO_ENTRIES {
            guard.pop_front();
        }

        let undo_token = format!("undo_{}", Uuid::new_v4().simple());
        guard.push_back(UndoEntry {
            undo_token: undo_token.clone(),
            workspace_id: workspace_id.to_string(),
            relative_path: relative_path.to_string(),
            existed_before,
            previous_bytes,
            previous_sha256,
            written_sha256,
        });
        Ok(undo_token)
    }

    fn peek(&self, undo_token: Option<&str>) -> Result<UndoEntry, FsToolError> {
        let guard = self
            .entries
            .lock()
            .map_err(|_| FsToolError::Io("undo store lock poisoned".to_string()))?;

        match undo_token {
            Some(token) => guard
                .iter()
                .rev()
                .find(|e| e.undo_token == token)
                .cloned()
                .ok_or_else(|| {
                    FsToolError::UndoNotFound(format!("undo token '{token}' not found"))
                }),
            None => guard
                .back()
                .cloned()
                .ok_or_else(|| FsToolError::UndoNotFound("undo stack is empty".to_string())),
        }
    }

    fn remove_token(&self, undo_token: &str) -> Result<(), FsToolError> {
        let mut guard = self
            .entries
            .lock()
            .map_err(|_| FsToolError::Io("undo store lock poisoned".to_string()))?;
        if let Some(pos) = guard.iter().rposition(|e| e.undo_token == undo_token) {
            guard.remove(pos);
        }
        Ok(())
    }

    /// Returns metadata for active snapshots (newest first, never exposing raw file bytes).
    pub fn list_metadata(&self) -> Result<Vec<UndoSnapshotMeta>, FsToolError> {
        let guard = self
            .entries
            .lock()
            .map_err(|_| FsToolError::Io("undo store lock poisoned".to_string()))?;
        Ok(guard
            .iter()
            .rev()
            .map(|e| UndoSnapshotMeta {
                undo_token: e.undo_token.clone(),
                workspace_id: e.workspace_id.clone(),
                relative_path: e.relative_path.clone(),
                existed_before: e.existed_before,
                previous_sha256: e.previous_sha256.clone(),
                written_sha256: e.written_sha256.clone(),
            })
            .collect())
    }
}

/// Ephemeral local evidence metadata used by the server to mint `L#` handles (ADR-0045 §4.6, §7.1).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LocalEvidenceMetadata {
    pub workspace_root_id: String,
    pub relative_path: String,
    pub sha256: String,
    pub start_line: usize,
    pub end_line: usize,
}

// ---------------------------------------------------------------------------
// Input & output contracts for local.fs.*
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Deserialize)]
pub struct FsListInput {
    pub workspace_id: String,
    #[serde(default)]
    pub path: Option<String>,
    #[serde(default)]
    pub max_depth: Option<usize>,
    #[serde(default)]
    pub limit: Option<usize>,
    #[serde(default)]
    pub include_ignored: bool,
    #[serde(default)]
    pub approval: Option<LocalApprovalToken>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FsEntryKind {
    File,
    Directory,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FsListEntry {
    pub relative_path: String,
    pub name: String,
    pub kind: FsEntryKind,
    pub size_bytes: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FsListResult {
    pub workspace_id: String,
    pub base_path: String,
    pub entries: Vec<FsListEntry>,
    pub truncated: bool,
    pub total_returned: usize,
    pub skipped_denied: usize,
    pub args_hash: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct FsSearchInput {
    pub workspace_id: String,
    #[serde(default)]
    pub query: Option<String>,
    #[serde(default)]
    pub path: Option<String>,
    #[serde(default)]
    pub file_glob: Option<String>,
    #[serde(default)]
    pub case_sensitive: bool,
    #[serde(default)]
    pub max_matches: Option<usize>,
    #[serde(default)]
    pub approval: Option<LocalApprovalToken>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FsSearchMatch {
    pub relative_path: String,
    pub line_number: usize,
    pub snippet: String,
    pub sha256: String,
    pub evidence: LocalEvidenceMetadata,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FsSearchResult {
    pub workspace_id: String,
    pub matches: Vec<FsSearchMatch>,
    pub files_scanned: usize,
    pub files_skipped_binary: usize,
    pub truncated: bool,
    pub args_hash: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct FsReadInput {
    pub workspace_id: String,
    pub path: String,
    #[serde(default)]
    pub start_line: Option<usize>,
    #[serde(default)]
    pub end_line: Option<usize>,
    #[serde(default)]
    pub max_bytes: Option<usize>,
    #[serde(default)]
    pub approval: Option<LocalApprovalToken>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FsReadResult {
    pub workspace_id: String,
    pub relative_path: String,
    pub content: String,
    pub sha256: String,
    pub start_line: usize,
    pub end_line: usize,
    pub total_lines: usize,
    pub bytes_returned: usize,
    pub truncated: bool,
    pub evidence: LocalEvidenceMetadata,
    pub args_hash: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct FsWriteInput {
    pub workspace_id: String,
    pub path: String,
    pub content: String,
    #[serde(default)]
    pub expected_sha256: Option<String>,
    #[serde(default)]
    pub create_only: bool,
    #[serde(default)]
    pub approval: Option<LocalApprovalToken>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PatchEdit {
    pub old_text: String,
    pub new_text: String,
    #[serde(default)]
    pub replace_all: bool,
}

#[derive(Debug, Clone, Deserialize)]
pub struct FsPatchInput {
    pub workspace_id: String,
    pub path: String,
    pub edits: Vec<PatchEdit>,
    #[serde(default)]
    pub expected_sha256: Option<String>,
    #[serde(default)]
    pub approval: Option<LocalApprovalToken>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FsWriteResult {
    pub workspace_id: String,
    pub relative_path: String,
    pub sha256: String,
    pub previous_sha256: Option<String>,
    pub bytes_written: usize,
    pub created: bool,
    pub unified_diff: String,
    pub undo_token: String,
    pub approval_mode_applied: LocalApprovalMode,
    pub args_hash: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct FsUndoInput {
    #[serde(default)]
    pub undo_token: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UndoAction {
    Restored,
    RemovedCreatedFile,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FsUndoResult {
    pub undo_token: String,
    pub workspace_id: String,
    pub relative_path: String,
    pub action: UndoAction,
    pub restored_sha256: Option<String>,
    pub bytes_restored: usize,
}

// ---------------------------------------------------------------------------
// Tool implementations
// ---------------------------------------------------------------------------

/// `local.fs.list`: bounded directory listing inside a mounted workspace, validating every
/// entry through `resolve_within_workspace` and skipping sensitive/escaping entries.
pub fn local_fs_list(
    ctx: &FsPolicyContext,
    input: &FsListInput,
    approval_store: &ApprovalStore,
) -> Result<FsToolOutcome<FsListResult>, FsToolError> {
    if !ctx.local_execution_allowed {
        return Err(FsToolError::LocalExecutionDisabled(
            "local execution is disabled by policy".to_string(),
        ));
    }

    let candidate = normalize_optional_subpath(input.path.as_deref());
    let path_opts = ctx.path_options(false);
    let resolved_base = resolve_within_workspace(&ctx.workspace.root_path, &candidate, &path_opts)?;

    if !resolved_base.exists {
        return Err(FsToolError::NotFound(format!(
            "directory '{}' does not exist",
            resolved_base.relative_posix_path
        )));
    }
    let base_meta =
        fs::metadata(&resolved_base.resolved_path).map_err(|e| FsToolError::Io(e.to_string()))?;
    if !base_meta.is_dir() {
        return Err(FsToolError::NotADirectory(format!(
            "'{}' is not a directory",
            resolved_base.relative_posix_path
        )));
    }

    let max_depth = input
        .max_depth
        .unwrap_or(DEFAULT_LIST_MAX_DEPTH)
        .clamp(1, MAX_LIST_MAX_DEPTH);
    let limit = input
        .limit
        .unwrap_or(DEFAULT_LIST_LIMIT)
        .clamp(1, MAX_LIST_LIMIT);

    let args_hash = compute_args_hash(&serde_json::json!({
        "workspace_id": ctx.workspace.id,
        "path": resolved_base.relative_posix_path,
        "max_depth": max_depth,
        "limit": limit,
        "include_ignored": input.include_ignored,
    }));

    if ctx.approval_mode == LocalApprovalMode::ConfirmAll {
        if let Some(ref token) = input.approval {
            approval_store.verify_and_consume(token, "local.fs.list", &args_hash)?;
        } else {
            let challenge = approval_store.register_challenge(ApprovalChallengeRequest {
                tool: "local.fs.list",
                workspace_id: &ctx.workspace.id,
                canonical_path: &resolved_base.resolved_path,
                relative_path: &resolved_base.relative_posix_path,
                unified_diff: None,
                args_hash,
                approval_mode: ctx.approval_mode,
            })?;
            return Ok(FsToolOutcome::ApprovalRequired(challenge));
        }
    }

    let mut entries = Vec::new();
    let mut truncated = false;
    let mut skipped_denied = 0usize;

    let mut queue: VecDeque<(PathBuf, String, usize)> = VecDeque::new();
    queue.push_back((
        resolved_base.resolved_path.clone(),
        resolved_base.relative_posix_path.clone(),
        0,
    ));

    while let Some((dir_path, rel_prefix, depth)) = queue.pop_front() {
        if depth >= max_depth {
            continue;
        }
        let read_dir = match fs::read_dir(&dir_path) {
            Ok(rd) => rd,
            Err(_) => continue,
        };

        let mut children: Vec<(String, PathBuf)> = read_dir
            .filter_map(|e| e.ok())
            .map(|e| (e.file_name().to_string_lossy().to_string(), e.path()))
            .collect();
        children.sort_by(|a, b| a.0.cmp(&b.0));

        for (name, child_path) in children {
            let child_rel = join_posix(&rel_prefix, &name);
            if !input.include_ignored && is_default_ignored(&child_rel, &name) {
                continue;
            }

            let resolved_child =
                match resolve_within_workspace(&ctx.workspace.root_path, &child_rel, &path_opts) {
                    Ok(r) => r,
                    Err(_) => {
                        skipped_denied += 1;
                        continue;
                    }
                };

            let sym_meta = match fs::symlink_metadata(&child_path) {
                Ok(m) => m,
                Err(_) => continue,
            };
            let is_link = is_symlink_or_reparse(&sym_meta);
            let meta = match fs::metadata(&resolved_child.resolved_path) {
                Ok(m) => m,
                Err(_) => continue,
            };

            if entries.len() >= limit {
                truncated = true;
                break;
            }

            let (kind, size_bytes) = if meta.is_dir() {
                (FsEntryKind::Directory, None)
            } else {
                (FsEntryKind::File, Some(meta.len()))
            };

            entries.push(FsListEntry {
                relative_path: resolved_child.relative_posix_path.clone(),
                name,
                kind,
                size_bytes,
            });

            // Never recurse into symlinked directories to prevent cycles.
            if kind == FsEntryKind::Directory && !is_link && depth + 1 < max_depth {
                queue.push_back((
                    resolved_child.resolved_path,
                    resolved_child.relative_posix_path,
                    depth + 1,
                ));
            }
        }

        if truncated {
            break;
        }
    }

    let total_returned = entries.len();
    Ok(FsToolOutcome::Completed(FsListResult {
        workspace_id: ctx.workspace.id.clone(),
        base_path: resolved_base.relative_posix_path,
        entries,
        truncated,
        total_returned,
        skipped_denied,
        args_hash,
    }))
}

/// `local.fs.search`: bounded text/glob search inside a mounted workspace. Skips binary files,
/// sensitive/denied paths, symlink escapes, and `.gitignore` entries; caps match count and
/// snippet length; returns `L#` local evidence metadata per match.
pub fn local_fs_search(
    ctx: &FsPolicyContext,
    input: &FsSearchInput,
    approval_store: &ApprovalStore,
) -> Result<FsToolOutcome<FsSearchResult>, FsToolError> {
    if !ctx.local_execution_allowed {
        return Err(FsToolError::LocalExecutionDisabled(
            "local execution is disabled by policy".to_string(),
        ));
    }

    let query = input
        .query
        .as_deref()
        .map(str::trim)
        .filter(|q| !q.is_empty());
    let file_glob = input
        .file_glob
        .as_deref()
        .map(str::trim)
        .filter(|g| !g.is_empty());
    if query.is_none() && file_glob.is_none() {
        return Err(FsToolError::InvalidArgument(
            "at least one of 'query' or 'file_glob' must be non-empty".to_string(),
        ));
    }

    let candidate = normalize_optional_subpath(input.path.as_deref());
    let path_opts = ctx.path_options(false);
    let resolved_base = resolve_within_workspace(&ctx.workspace.root_path, &candidate, &path_opts)?;
    if !resolved_base.exists {
        return Err(FsToolError::NotFound(format!(
            "search path '{}' does not exist",
            resolved_base.relative_posix_path
        )));
    }

    let max_matches = input
        .max_matches
        .unwrap_or(DEFAULT_SEARCH_MAX_MATCHES)
        .clamp(1, MAX_SEARCH_MAX_MATCHES);

    let args_hash = compute_args_hash(&serde_json::json!({
        "workspace_id": ctx.workspace.id,
        "query": query,
        "path": resolved_base.relative_posix_path,
        "file_glob": file_glob,
        "case_sensitive": input.case_sensitive,
        "max_matches": max_matches,
    }));

    if ctx.approval_mode == LocalApprovalMode::ConfirmAll {
        if let Some(ref token) = input.approval {
            approval_store.verify_and_consume(token, "local.fs.search", &args_hash)?;
        } else {
            let challenge = approval_store.register_challenge(ApprovalChallengeRequest {
                tool: "local.fs.search",
                workspace_id: &ctx.workspace.id,
                canonical_path: &resolved_base.resolved_path,
                relative_path: &resolved_base.relative_posix_path,
                unified_diff: None,
                args_hash,
                approval_mode: ctx.approval_mode,
            })?;
            return Ok(FsToolOutcome::ApprovalRequired(challenge));
        }
    }

    let gitignore_patterns = load_gitignore_patterns(&resolved_base.canonical_root);
    let normalized_glob = file_glob.map(|g| g.replace('\\', "/").to_ascii_lowercase());
    let needle_lower = query.map(|q| q.to_ascii_lowercase());

    let mut matches = Vec::new();
    let mut files_scanned = 0usize;
    let mut files_skipped_binary = 0usize;
    let mut truncated = false;

    let mut stack: Vec<(PathBuf, String)> = Vec::new();
    let base_meta =
        fs::metadata(&resolved_base.resolved_path).map_err(|e| FsToolError::Io(e.to_string()))?;

    let mut candidate_files: Vec<(PathBuf, String)> = Vec::new();
    if base_meta.is_file() {
        candidate_files.push((
            resolved_base.resolved_path.clone(),
            resolved_base.relative_posix_path.clone(),
        ));
    } else {
        stack.push((
            resolved_base.resolved_path.clone(),
            resolved_base.relative_posix_path.clone(),
        ));
        while let Some((dir_path, rel_prefix)) = stack.pop() {
            let read_dir = match fs::read_dir(&dir_path) {
                Ok(rd) => rd,
                Err(_) => continue,
            };
            let mut children: Vec<(String, PathBuf)> = read_dir
                .filter_map(|e| e.ok())
                .map(|e| (e.file_name().to_string_lossy().to_string(), e.path()))
                .collect();
            children.sort_by(|a, b| a.0.cmp(&b.0));

            let mut subdirs = Vec::new();
            for (name, child_path) in children {
                let child_rel = join_posix(&rel_prefix, &name);
                if is_default_ignored(&child_rel, &name) {
                    continue;
                }
                let sym_meta = match fs::symlink_metadata(&child_path) {
                    Ok(m) => m,
                    Err(_) => continue,
                };
                let is_link = is_symlink_or_reparse(&sym_meta);
                let resolved_child = match resolve_within_workspace(
                    &ctx.workspace.root_path,
                    &child_rel,
                    &path_opts,
                ) {
                    Ok(r) => r,
                    Err(_) => continue,
                };
                let meta = match fs::metadata(&resolved_child.resolved_path) {
                    Ok(m) => m,
                    Err(_) => continue,
                };
                if matches_gitignore(
                    &gitignore_patterns,
                    &resolved_child.relative_posix_path,
                    &name,
                    meta.is_dir(),
                ) {
                    continue;
                }
                if meta.is_dir() {
                    if !is_link {
                        subdirs.push((
                            resolved_child.resolved_path,
                            resolved_child.relative_posix_path,
                        ));
                    }
                } else if meta.is_file() {
                    candidate_files.push((
                        resolved_child.resolved_path,
                        resolved_child.relative_posix_path,
                    ));
                }
            }
            // Push subdirs in reverse so alphabetical order is preserved on pop.
            for sub in subdirs.into_iter().rev() {
                stack.push(sub);
            }
        }
    }

    'files: for (file_path, rel_path) in candidate_files {
        if let Some(ref glob_pat) = normalized_glob {
            if !glob_matches_path(glob_pat, &rel_path) {
                continue;
            }
        }

        let meta = match fs::metadata(&file_path) {
            Ok(m) => m,
            Err(_) => continue,
        };
        if meta.len() > MAX_SEARCH_FILE_BYTES {
            continue;
        }

        let bytes = match fs::read(&file_path) {
            Ok(b) => b,
            Err(_) => continue,
        };
        if is_binary_bytes(&bytes) {
            files_skipped_binary += 1;
            continue;
        }
        let text = match std::str::from_utf8(&bytes) {
            Ok(s) => s,
            Err(_) => {
                files_skipped_binary += 1;
                continue;
            }
        };

        files_scanned += 1;

        match query {
            Some(q) => {
                let mut cached_sha256: Option<String> = None;
                for (idx, line) in text.lines().enumerate() {
                    let matched = if input.case_sensitive {
                        line.contains(q)
                    } else {
                        line.to_ascii_lowercase()
                            .contains(needle_lower.as_deref().unwrap_or(""))
                    };
                    if matched {
                        if matches.len() >= max_matches {
                            truncated = true;
                            break 'files;
                        }
                        let sha256 = cached_sha256
                            .get_or_insert_with(|| sha256_hex(&bytes))
                            .clone();
                        let line_number = idx + 1;
                        matches.push(FsSearchMatch {
                            relative_path: rel_path.clone(),
                            line_number,
                            snippet: truncate_chars(line, MAX_SEARCH_LINE_CHARS),
                            sha256: sha256.clone(),
                            evidence: LocalEvidenceMetadata {
                                workspace_root_id: ctx.workspace.id.clone(),
                                relative_path: rel_path.clone(),
                                sha256,
                                start_line: line_number,
                                end_line: line_number,
                            },
                        });
                    }
                }
            }
            None => {
                if matches.len() >= max_matches {
                    truncated = true;
                    break 'files;
                }
                let sha256 = sha256_hex(&bytes);
                let first_line = text.lines().next().unwrap_or("");
                matches.push(FsSearchMatch {
                    relative_path: rel_path.clone(),
                    line_number: 1,
                    snippet: truncate_chars(first_line, MAX_SEARCH_LINE_CHARS),
                    sha256: sha256.clone(),
                    evidence: LocalEvidenceMetadata {
                        workspace_root_id: ctx.workspace.id.clone(),
                        relative_path: rel_path.clone(),
                        sha256,
                        start_line: 1,
                        end_line: 1,
                    },
                });
            }
        }
    }

    Ok(FsToolOutcome::Completed(FsSearchResult {
        workspace_id: ctx.workspace.id.clone(),
        matches,
        files_scanned,
        files_skipped_binary,
        truncated,
        args_hash,
    }))
}

/// `local.fs.read`: bounded line-range read with binary rejection, hard byte cap (128 KiB),
/// whole-file SHA-256 digest, and `L#` local evidence metadata.
pub fn local_fs_read(
    ctx: &FsPolicyContext,
    input: &FsReadInput,
    approval_store: &ApprovalStore,
) -> Result<FsToolOutcome<FsReadResult>, FsToolError> {
    if !ctx.local_execution_allowed {
        return Err(FsToolError::LocalExecutionDisabled(
            "local execution is disabled by policy".to_string(),
        ));
    }

    let req_start = input.start_line.unwrap_or(1);
    if req_start == 0 {
        return Err(FsToolError::InvalidArgument(
            "start_line must be >= 1".to_string(),
        ));
    }
    if let Some(end) = input.end_line {
        if end == 0 {
            return Err(FsToolError::InvalidArgument(
                "end_line must be >= 1".to_string(),
            ));
        }
        if end < req_start {
            return Err(FsToolError::InvalidArgument(
                "end_line must be >= start_line".to_string(),
            ));
        }
    }

    let max_bytes = input
        .max_bytes
        .unwrap_or(DEFAULT_READ_MAX_BYTES)
        .clamp(1, HARD_READ_MAX_BYTES);

    let path_opts = ctx.path_options(false);
    let resolved = resolve_within_workspace(&ctx.workspace.root_path, &input.path, &path_opts)?;
    if !resolved.exists {
        return Err(FsToolError::NotFound(format!(
            "file '{}' does not exist",
            resolved.relative_posix_path
        )));
    }

    let meta = fs::metadata(&resolved.resolved_path).map_err(|e| FsToolError::Io(e.to_string()))?;
    if !meta.is_file() {
        return Err(FsToolError::NotAFile(format!(
            "'{}' is not a regular file",
            resolved.relative_posix_path
        )));
    }
    if meta.len() > MAX_READ_SOURCE_FILE_BYTES {
        return Err(FsToolError::SizeLimitExceeded(format!(
            "file '{}' ({} bytes) exceeds maximum readable file size ({MAX_READ_SOURCE_FILE_BYTES} bytes)",
            resolved.relative_posix_path,
            meta.len()
        )));
    }

    let args_hash = compute_args_hash(&serde_json::json!({
        "workspace_id": ctx.workspace.id,
        "path": resolved.relative_posix_path,
        "start_line": req_start,
        "end_line": input.end_line,
        "max_bytes": max_bytes,
    }));

    if ctx.approval_mode == LocalApprovalMode::ConfirmAll {
        if let Some(ref token) = input.approval {
            approval_store.verify_and_consume(token, "local.fs.read", &args_hash)?;
        } else {
            let challenge = approval_store.register_challenge(ApprovalChallengeRequest {
                tool: "local.fs.read",
                workspace_id: &ctx.workspace.id,
                canonical_path: &resolved.resolved_path,
                relative_path: &resolved.relative_posix_path,
                unified_diff: None,
                args_hash,
                approval_mode: ctx.approval_mode,
            })?;
            return Ok(FsToolOutcome::ApprovalRequired(challenge));
        }
    }

    // Probe initial bytes for binary content before full scan.
    let mut probe_file =
        File::open(&resolved.resolved_path).map_err(|e| FsToolError::Io(e.to_string()))?;
    let mut probe = vec![0u8; BINARY_PROBE_BYTES];
    let probe_len = probe_file
        .read(&mut probe)
        .map_err(|e| FsToolError::Io(e.to_string()))?;
    probe.truncate(probe_len);
    if is_binary_prefix(&probe) {
        return Err(FsToolError::BinaryFileRejected(format!(
            "file '{}' appears to be binary and cannot be read as text",
            resolved.relative_posix_path
        )));
    }

    // Stream file line-by-line while computing exact whole-file SHA-256.
    let file = File::open(&resolved.resolved_path).map_err(|e| FsToolError::Io(e.to_string()))?;
    let mut reader = BufReader::new(file);
    let mut hasher = Sha256::new();
    let mut raw_buf = Vec::new();

    let mut content = String::new();
    let mut total_lines = 0usize;
    let mut first_returned_line = 0usize;
    let mut last_returned_line = 0usize;
    let mut truncated = false;

    loop {
        raw_buf.clear();
        let n = reader
            .read_until(b'\n', &mut raw_buf)
            .map_err(|e| FsToolError::Io(e.to_string()))?;
        if n == 0 {
            break;
        }
        hasher.update(&raw_buf);

        if raw_buf.contains(&0) {
            return Err(FsToolError::BinaryFileRejected(format!(
                "file '{}' contains NUL bytes and cannot be read as text",
                resolved.relative_posix_path
            )));
        }
        let line_str = std::str::from_utf8(&raw_buf).map_err(|_| {
            FsToolError::BinaryFileRejected(format!(
                "file '{}' is not valid UTF-8",
                resolved.relative_posix_path
            ))
        })?;

        total_lines += 1;
        let in_range =
            total_lines >= req_start && input.end_line.map_or(true, |e| total_lines <= e);
        if in_range && !truncated {
            if content.len() + line_str.len() <= max_bytes {
                if first_returned_line == 0 {
                    first_returned_line = total_lines;
                }
                last_returned_line = total_lines;
                content.push_str(line_str);
            } else {
                // If nothing has been captured yet, return a UTF-8 safe prefix of this line.
                if content.is_empty() {
                    let prefix = truncate_utf8_bytes(line_str, max_bytes);
                    first_returned_line = total_lines;
                    last_returned_line = total_lines;
                    content.push_str(prefix);
                }
                truncated = true;
            }
        }
    }

    let sha256 = hex::encode(hasher.finalize());
    let bytes_returned = content.len();
    let (start_line, end_line) = if first_returned_line > 0 {
        (first_returned_line, last_returned_line)
    } else {
        (0, 0)
    };

    Ok(FsToolOutcome::Completed(FsReadResult {
        workspace_id: ctx.workspace.id.clone(),
        relative_path: resolved.relative_posix_path.clone(),
        content,
        sha256: sha256.clone(),
        start_line,
        end_line,
        total_lines,
        bytes_returned,
        truncated,
        evidence: LocalEvidenceMetadata {
            workspace_root_id: ctx.workspace.id.clone(),
            relative_path: resolved.relative_posix_path,
            sha256,
            start_line,
            end_line,
        },
        args_hash,
    }))
}

/// `local.fs.write`: workspace-contained atomic file write with optimistic `expected_sha256`
/// concurrency check, unified diff preview, `LocalApprovalMode` enforcement, and 1-click Undo
/// snapshot capture.
pub fn local_fs_write(
    ctx: &FsPolicyContext,
    input: &FsWriteInput,
    undo_store: &UndoStore,
    approval_store: &ApprovalStore,
) -> Result<FsToolOutcome<FsWriteResult>, FsToolError> {
    if !ctx.local_execution_allowed {
        return Err(FsToolError::LocalExecutionDisabled(
            "local execution is disabled by policy".to_string(),
        ));
    }
    if input.content.len() > MAX_WRITE_BYTES {
        return Err(FsToolError::SizeLimitExceeded(format!(
            "write payload ({} bytes) exceeds limit ({MAX_WRITE_BYTES} bytes)",
            input.content.len()
        )));
    }

    let path_opts = ctx.path_options(true);
    let resolved = resolve_within_workspace(&ctx.workspace.root_path, &input.path, &path_opts)?;

    let (existed_before, previous_bytes, previous_sha256, previous_text) = if resolved.exists {
        let meta =
            fs::metadata(&resolved.resolved_path).map_err(|e| FsToolError::Io(e.to_string()))?;
        if !meta.is_file() {
            return Err(FsToolError::NotAFile(format!(
                "'{}' is not a regular file",
                resolved.relative_posix_path
            )));
        }
        if input.create_only {
            return Err(FsToolError::Conflict(format!(
                "file '{}' already exists and create_only=true",
                resolved.relative_posix_path
            )));
        }
        let prev = fs::read(&resolved.resolved_path).map_err(|e| FsToolError::Io(e.to_string()))?;
        let prev_hash = sha256_hex(&prev);
        let prev_str = String::from_utf8_lossy(&prev).into_owned();
        (true, Some(prev), Some(prev_hash), prev_str)
    } else {
        (false, None, None, String::new())
    };

    check_expected_sha256(
        input.expected_sha256.as_deref(),
        previous_sha256.as_deref(),
        &resolved.relative_posix_path,
    )?;

    let unified_diff = generate_unified_diff(
        &resolved.relative_posix_path,
        &previous_text,
        &input.content,
        !existed_before,
    );

    let args_hash = compute_args_hash(&serde_json::json!({
        "workspace_id": ctx.workspace.id,
        "path": resolved.relative_posix_path,
        "content": input.content,
        "expected_sha256": input.expected_sha256,
        "create_only": input.create_only,
    }));

    if ctx.approval_mode != LocalApprovalMode::AutoApprove {
        if let Some(ref token) = input.approval {
            approval_store.verify_and_consume(token, "local.fs.write", &args_hash)?;
        } else {
            let challenge = approval_store.register_challenge(ApprovalChallengeRequest {
                tool: "local.fs.write",
                workspace_id: &ctx.workspace.id,
                canonical_path: &resolved.resolved_path,
                relative_path: &resolved.relative_posix_path,
                unified_diff: Some(unified_diff),
                args_hash,
                approval_mode: ctx.approval_mode,
            })?;
            return Ok(FsToolOutcome::ApprovalRequired(challenge));
        }
    }

    atomic_write_bytes(
        &resolved.resolved_path,
        &resolved.canonical_root,
        input.content.as_bytes(),
    )?;

    let written_sha256 = sha256_hex(input.content.as_bytes());
    let undo_token = undo_store.push_snapshot(
        &ctx.workspace.id,
        &resolved.relative_posix_path,
        existed_before,
        previous_bytes,
        previous_sha256.clone(),
        written_sha256.clone(),
    )?;

    Ok(FsToolOutcome::Completed(FsWriteResult {
        workspace_id: ctx.workspace.id.clone(),
        relative_path: resolved.relative_posix_path,
        sha256: written_sha256,
        previous_sha256,
        bytes_written: input.content.len(),
        created: !existed_before,
        unified_diff,
        undo_token,
        approval_mode_applied: ctx.approval_mode,
        args_hash,
    }))
}

/// `local.fs.patch`: structured search/replace patch with optimistic `expected_sha256`
/// concurrency check, unified diff preview, `LocalApprovalMode` enforcement, atomic swap,
/// and 1-click Undo snapshot capture.
pub fn local_fs_patch(
    ctx: &FsPolicyContext,
    input: &FsPatchInput,
    undo_store: &UndoStore,
    approval_store: &ApprovalStore,
) -> Result<FsToolOutcome<FsWriteResult>, FsToolError> {
    if !ctx.local_execution_allowed {
        return Err(FsToolError::LocalExecutionDisabled(
            "local execution is disabled by policy".to_string(),
        ));
    }
    if input.edits.is_empty() {
        return Err(FsToolError::InvalidArgument(
            "edits must contain at least one patch edit".to_string(),
        ));
    }
    for (idx, edit) in input.edits.iter().enumerate() {
        if edit.old_text.is_empty() {
            return Err(FsToolError::InvalidArgument(format!(
                "edits[{idx}].old_text must not be empty"
            )));
        }
    }

    let path_opts = ctx.path_options(true);
    let resolved = resolve_within_workspace(&ctx.workspace.root_path, &input.path, &path_opts)?;
    if !resolved.exists {
        return Err(FsToolError::NotFound(format!(
            "file '{}' does not exist",
            resolved.relative_posix_path
        )));
    }
    let meta = fs::metadata(&resolved.resolved_path).map_err(|e| FsToolError::Io(e.to_string()))?;
    if !meta.is_file() {
        return Err(FsToolError::NotAFile(format!(
            "'{}' is not a regular file",
            resolved.relative_posix_path
        )));
    }

    let previous_bytes =
        fs::read(&resolved.resolved_path).map_err(|e| FsToolError::Io(e.to_string()))?;
    if is_binary_bytes(&previous_bytes) {
        return Err(FsToolError::BinaryFileRejected(format!(
            "cannot patch binary file '{}'",
            resolved.relative_posix_path
        )));
    }
    let previous_text = std::str::from_utf8(&previous_bytes)
        .map_err(|_| {
            FsToolError::BinaryFileRejected(format!(
                "file '{}' is not valid UTF-8",
                resolved.relative_posix_path
            ))
        })?
        .to_string();
    let previous_sha256 = sha256_hex(&previous_bytes);

    check_expected_sha256(
        input.expected_sha256.as_deref(),
        Some(previous_sha256.as_str()),
        &resolved.relative_posix_path,
    )?;

    let mut patched = previous_text.clone();
    for (idx, edit) in input.edits.iter().enumerate() {
        let count = patched.matches(&edit.old_text).count();
        if count == 0 {
            return Err(FsToolError::PatchFailed(format!(
                "edits[{idx}]: old_text not found in '{}'",
                resolved.relative_posix_path
            )));
        }
        if !edit.replace_all && count > 1 {
            return Err(FsToolError::PatchFailed(format!(
                "edits[{idx}]: ambiguous old_text matched {count} times in '{}' (provide more context or set replace_all=true)",
                resolved.relative_posix_path
            )));
        }
        patched = if edit.replace_all {
            patched.replace(&edit.old_text, &edit.new_text)
        } else {
            patched.replacen(&edit.old_text, &edit.new_text, 1)
        };
    }

    if patched.len() > MAX_WRITE_BYTES {
        return Err(FsToolError::SizeLimitExceeded(format!(
            "patched content ({} bytes) exceeds limit ({MAX_WRITE_BYTES} bytes)",
            patched.len()
        )));
    }

    let unified_diff = generate_unified_diff(
        &resolved.relative_posix_path,
        &previous_text,
        &patched,
        false,
    );

    let args_hash = compute_args_hash(&serde_json::json!({
        "workspace_id": ctx.workspace.id,
        "path": resolved.relative_posix_path,
        "edits": input.edits,
        "expected_sha256": input.expected_sha256,
    }));

    if ctx.approval_mode != LocalApprovalMode::AutoApprove {
        if let Some(ref token) = input.approval {
            approval_store.verify_and_consume(token, "local.fs.patch", &args_hash)?;
        } else {
            let challenge = approval_store.register_challenge(ApprovalChallengeRequest {
                tool: "local.fs.patch",
                workspace_id: &ctx.workspace.id,
                canonical_path: &resolved.resolved_path,
                relative_path: &resolved.relative_posix_path,
                unified_diff: Some(unified_diff),
                args_hash,
                approval_mode: ctx.approval_mode,
            })?;
            return Ok(FsToolOutcome::ApprovalRequired(challenge));
        }
    }

    atomic_write_bytes(
        &resolved.resolved_path,
        &resolved.canonical_root,
        patched.as_bytes(),
    )?;

    let written_sha256 = sha256_hex(patched.as_bytes());
    let undo_token = undo_store.push_snapshot(
        &ctx.workspace.id,
        &resolved.relative_posix_path,
        true,
        Some(previous_bytes),
        Some(previous_sha256.clone()),
        written_sha256.clone(),
    )?;

    Ok(FsToolOutcome::Completed(FsWriteResult {
        workspace_id: ctx.workspace.id.clone(),
        relative_path: resolved.relative_posix_path,
        sha256: written_sha256,
        previous_sha256: Some(previous_sha256),
        bytes_written: patched.len(),
        created: false,
        unified_diff,
        undo_token,
        approval_mode_applied: ctx.approval_mode,
        args_hash,
    }))
}

/// `local.fs.undo`: 1-click Undo restoring the previous file content (or removing a newly
/// created file) atomically after re-verifying workspace containment.
pub fn local_fs_undo(
    profile: &ServerProfile,
    mdm: &MdmPolicy,
    app_data_dir: Option<PathBuf>,
    input: &FsUndoInput,
    undo_store: &UndoStore,
) -> Result<FsUndoResult, FsToolError> {
    let entry = undo_store.peek(input.undo_token.as_deref())?;

    let ctx =
        FsPolicyContext::from_profile(profile, mdm, &entry.workspace_id, app_data_dir, None, None)?;

    let path_opts = ctx.path_options(true);
    let resolved =
        resolve_within_workspace(&ctx.workspace.root_path, &entry.relative_path, &path_opts)?;

    let result = if entry.existed_before {
        let prev_bytes = entry.previous_bytes.as_deref().unwrap_or(&[]);
        atomic_write_bytes(
            &resolved.resolved_path,
            &resolved.canonical_root,
            prev_bytes,
        )?;
        FsUndoResult {
            undo_token: entry.undo_token.clone(),
            workspace_id: entry.workspace_id.clone(),
            relative_path: entry.relative_path.clone(),
            action: UndoAction::Restored,
            restored_sha256: entry.previous_sha256.clone(),
            bytes_restored: prev_bytes.len(),
        }
    } else {
        if resolved.resolved_path.exists() {
            let sym_meta = fs::symlink_metadata(&resolved.resolved_path)
                .map_err(|e| FsToolError::Io(e.to_string()))?;
            if is_symlink_or_reparse(&sym_meta) {
                return Err(FsToolError::Workspace(WorkspaceError::WorkspaceEscape(
                    "refusing to remove symlink during undo".to_string(),
                )));
            }
            if sym_meta.is_file() {
                fs::remove_file(&resolved.resolved_path)
                    .map_err(|e| FsToolError::Io(e.to_string()))?;
            }
        }
        FsUndoResult {
            undo_token: entry.undo_token.clone(),
            workspace_id: entry.workspace_id.clone(),
            relative_path: entry.relative_path.clone(),
            action: UndoAction::RemovedCreatedFile,
            restored_sha256: None,
            bytes_restored: 0,
        }
    };

    undo_store.remove_token(&entry.undo_token)?;
    Ok(result)
}

// ---------------------------------------------------------------------------
// Canonical hashing, atomic I/O, unified diff & helper utilities
// ---------------------------------------------------------------------------

/// Computes a deterministic SHA-256 hex digest over canonically key-sorted JSON.
pub fn compute_args_hash(value: &serde_json::Value) -> String {
    let canonical = canonicalize_json(value);
    let encoded = serde_json::to_string(&canonical).unwrap_or_default();
    sha256_hex(encoded.as_bytes())
}

fn canonicalize_json(value: &serde_json::Value) -> serde_json::Value {
    match value {
        serde_json::Value::Object(map) => {
            let sorted: BTreeMap<&String, serde_json::Value> =
                map.iter().map(|(k, v)| (k, canonicalize_json(v))).collect();
            let mut out = serde_json::Map::with_capacity(sorted.len());
            for (k, v) in sorted {
                out.insert(k.clone(), v);
            }
            serde_json::Value::Object(out)
        }
        serde_json::Value::Array(items) => {
            serde_json::Value::Array(items.iter().map(canonicalize_json).collect())
        }
        other => other.clone(),
    }
}

pub fn sha256_hex(bytes: &[u8]) -> String {
    hex::encode(Sha256::digest(bytes))
}

fn check_expected_sha256(
    expected: Option<&str>,
    actual: Option<&str>,
    relative_path: &str,
) -> Result<(), FsToolError> {
    let Some(raw_expected) = expected else {
        return Ok(());
    };
    let expected_norm = raw_expected.trim().to_ascii_lowercase();
    if expected_norm.is_empty() {
        return Err(FsToolError::InvalidArgument(
            "expected_sha256 must not be empty when provided".to_string(),
        ));
    }
    match actual {
        Some(actual_hash) if actual_hash.eq_ignore_ascii_case(&expected_norm) => Ok(()),
        Some(actual_hash) => Err(FsToolError::Conflict(format!(
            "optimistic concurrency conflict on '{relative_path}': expected sha256 {expected_norm}, found {actual_hash}"
        ))),
        None => Err(FsToolError::Conflict(format!(
            "optimistic concurrency conflict on '{relative_path}': expected sha256 {expected_norm}, but file does not exist"
        ))),
    }
}

/// Atomically writes `bytes` to `target_path` by writing + `sync_all`ing a sibling temp file
/// in the same directory and renaming it into place.
fn atomic_write_bytes(
    target_path: &Path,
    canonical_root: &Path,
    bytes: &[u8],
) -> Result<(), FsToolError> {
    let parent = target_path.parent().ok_or_else(|| {
        FsToolError::Io("target path has no parent directory for atomic write".to_string())
    })?;

    if !parent.exists() {
        fs::create_dir_all(parent).map_err(|e| FsToolError::Io(e.to_string()))?;
    }

    // Re-verify parent directory remains strictly inside canonical_root (TOCTOU defense).
    let canon_parent = fs::canonicalize(parent).map_err(|e| FsToolError::Io(e.to_string()))?;
    if !path_within_root(&strip_verbatim(canon_parent), canonical_root) {
        return Err(FsToolError::Workspace(WorkspaceError::WorkspaceEscape(
            "target parent directory escaped workspace root before atomic write".to_string(),
        )));
    }

    // Refuse overwriting a symlink swapped in between validation and write.
    if let Ok(sym_meta) = fs::symlink_metadata(target_path) {
        if is_symlink_or_reparse(&sym_meta) {
            return Err(FsToolError::Workspace(WorkspaceError::WorkspaceEscape(
                "refusing atomic write over symlink/reparse point".to_string(),
            )));
        }
    }

    let tmp_name = format!(".lumen-fs-tmp-{}.tmp", Uuid::new_v4().simple());
    let tmp_path = parent.join(tmp_name);

    let write_res = (|| -> std::io::Result<()> {
        let mut tmp_file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&tmp_path)?;
        tmp_file.write_all(bytes)?;
        tmp_file.sync_all()?;
        Ok(())
    })();

    if let Err(err) = write_res {
        let _ = fs::remove_file(&tmp_path);
        return Err(FsToolError::Io(format!(
            "failed writing temp file for atomic swap: {err}"
        )));
    }

    if let Err(err) = fs::rename(&tmp_path, target_path) {
        let _ = fs::remove_file(&tmp_path);
        return Err(FsToolError::Io(format!(
            "failed atomic rename into target path: {err}"
        )));
    }

    Ok(())
}

/// Generates a standard unified diff preview between `old_text` and `new_text`.
pub fn generate_unified_diff(
    relative_path: &str,
    old_text: &str,
    new_text: &str,
    is_new_file: bool,
) -> String {
    let old_lines: Vec<&str> = old_text.lines().collect();
    let new_lines: Vec<&str> = new_text.lines().collect();

    if old_lines == new_lines && !is_new_file {
        return String::new();
    }

    let old_header = if is_new_file {
        "/dev/null".to_string()
    } else {
        format!("a/{relative_path}")
    };
    let new_header = format!("b/{relative_path}");

    let ops = compute_diff_ops(&old_lines, &new_lines);
    let context = 3usize;

    // Identify indices of changed ops and group nearby changes into unified hunks.
    let change_indices: Vec<usize> = ops
        .iter()
        .enumerate()
        .filter_map(|(i, op)| match op {
            DiffOp::Equal(_) => None,
            DiffOp::Delete(_) | DiffOp::Insert(_) => Some(i),
        })
        .collect();

    if change_indices.is_empty() {
        return String::new();
    }

    let mut out = format!("--- {old_header}\n+++ {new_header}\n");

    let mut hunk_ranges: Vec<(usize, usize)> = Vec::new();
    for idx in change_indices {
        let start = idx.saturating_sub(context);
        let end = (idx + context + 1).min(ops.len());
        if let Some(last) = hunk_ranges.last_mut() {
            if start <= last.1 {
                last.1 = last.1.max(end);
                continue;
            }
        }
        hunk_ranges.push((start, end));
    }

    // Precompute 1-indexed (old_line, new_line) cursor before each op.
    let mut positions: Vec<(usize, usize)> = Vec::with_capacity(ops.len() + 1);
    let (mut o_pos, mut n_pos) = (1usize, 1usize);
    for op in &ops {
        positions.push((o_pos, n_pos));
        match op {
            DiffOp::Equal(_) => {
                o_pos += 1;
                n_pos += 1;
            }
            DiffOp::Delete(_) => o_pos += 1,
            DiffOp::Insert(_) => n_pos += 1,
        }
    }
    positions.push((o_pos, n_pos));

    for (start, end) in hunk_ranges {
        let (old_start_raw, new_start_raw) = positions[start];
        let mut old_count = 0usize;
        let mut new_count = 0usize;
        let mut body = String::new();

        for op in &ops[start..end] {
            match op {
                DiffOp::Equal(line) => {
                    old_count += 1;
                    new_count += 1;
                    body.push(' ');
                    body.push_str(line);
                    body.push('\n');
                }
                DiffOp::Delete(line) => {
                    old_count += 1;
                    body.push('-');
                    body.push_str(line);
                    body.push('\n');
                }
                DiffOp::Insert(line) => {
                    new_count += 1;
                    body.push('+');
                    body.push_str(line);
                    body.push('\n');
                }
            }
        }

        let old_start = if old_count == 0 {
            old_start_raw.saturating_sub(1)
        } else {
            old_start_raw
        };
        let new_start = if new_count == 0 {
            new_start_raw.saturating_sub(1)
        } else {
            new_start_raw
        };

        out.push_str(&format!(
            "@@ -{old_start},{old_count} +{new_start},{new_count} @@\n"
        ));
        out.push_str(&body);
    }

    out
}

#[derive(Debug, Clone, Copy)]
enum DiffOp<'a> {
    Equal(&'a str),
    Delete(&'a str),
    Insert(&'a str),
}

fn compute_diff_ops<'a>(old_lines: &[&'a str], new_lines: &[&'a str]) -> Vec<DiffOp<'a>> {
    let mut prefix = 0usize;
    let min_len = old_lines.len().min(new_lines.len());
    while prefix < min_len && old_lines[prefix] == new_lines[prefix] {
        prefix += 1;
    }

    let mut suffix = 0usize;
    while suffix < (old_lines.len() - prefix)
        && suffix < (new_lines.len() - prefix)
        && old_lines[old_lines.len() - 1 - suffix] == new_lines[new_lines.len() - 1 - suffix]
    {
        suffix += 1;
    }

    let old_mid = &old_lines[prefix..old_lines.len() - suffix];
    let new_mid = &new_lines[prefix..new_lines.len() - suffix];

    let mut ops = Vec::with_capacity(old_lines.len() + new_lines.len());
    for line in &old_lines[..prefix] {
        ops.push(DiffOp::Equal(line));
    }

    if old_mid.len().saturating_mul(new_mid.len()) <= MAX_LCS_CELLS {
        let m = old_mid.len();
        let n = new_mid.len();
        let mut dp = vec![0u32; (m + 1) * (n + 1)];
        let stride = n + 1;
        for i in (0..m).rev() {
            for j in (0..n).rev() {
                dp[i * stride + j] = if old_mid[i] == new_mid[j] {
                    dp[(i + 1) * stride + (j + 1)] + 1
                } else {
                    dp[(i + 1) * stride + j].max(dp[i * stride + (j + 1)])
                };
            }
        }

        let (mut i, mut j) = (0usize, 0usize);
        while i < m && j < n {
            if old_mid[i] == new_mid[j] {
                ops.push(DiffOp::Equal(old_mid[i]));
                i += 1;
                j += 1;
            } else if dp[(i + 1) * stride + j] >= dp[i * stride + (j + 1)] {
                ops.push(DiffOp::Delete(old_mid[i]));
                i += 1;
            } else {
                ops.push(DiffOp::Insert(new_mid[j]));
                j += 1;
            }
        }
        while i < m {
            ops.push(DiffOp::Delete(old_mid[i]));
            i += 1;
        }
        while j < n {
            ops.push(DiffOp::Insert(new_mid[j]));
            j += 1;
        }
    } else {
        for line in old_mid {
            ops.push(DiffOp::Delete(line));
        }
        for line in new_mid {
            ops.push(DiffOp::Insert(line));
        }
    }

    for line in &old_lines[old_lines.len() - suffix..] {
        ops.push(DiffOp::Equal(line));
    }

    ops
}

fn normalize_optional_subpath(raw: Option<&str>) -> String {
    match raw {
        None | Some("") => ".".to_string(),
        Some(s) => s.to_string(),
    }
}

fn join_posix(prefix: &str, name: &str) -> String {
    if prefix.is_empty() {
        name.to_string()
    } else {
        format!("{prefix}/{name}")
    }
}

fn is_default_ignored(rel_posix: &str, name: &str) -> bool {
    if name.eq_ignore_ascii_case("node_modules") {
        return true;
    }
    let lower = rel_posix.to_ascii_lowercase();
    lower == ".git/objects" || lower.starts_with(".git/objects/")
}

fn is_binary_bytes(bytes: &[u8]) -> bool {
    let probe_len = bytes.len().min(BINARY_PROBE_BYTES);
    if bytes[..probe_len].contains(&0) {
        return true;
    }
    std::str::from_utf8(bytes).is_err()
}

fn is_binary_prefix(prefix: &[u8]) -> bool {
    if prefix.contains(&0) {
        return true;
    }
    // Check UTF-8 validity allowing a split multi-byte sequence only at the very end of the window.
    match std::str::from_utf8(prefix) {
        Ok(_) => false,
        Err(err) => {
            if err.error_len().is_some() {
                true
            } else {
                // Incomplete trailing UTF-8 sequence is only valid when the window was truncated.
                prefix.len() < BINARY_PROBE_BYTES
            }
        }
    }
}

fn truncate_chars(s: &str, max_chars: usize) -> String {
    if s.chars().count() <= max_chars {
        return s.to_string();
    }
    let mut out: String = s.chars().take(max_chars).collect();
    out.push_str("...");
    out
}

fn truncate_utf8_bytes(s: &str, max_bytes: usize) -> &str {
    if s.len() <= max_bytes {
        return s;
    }
    let mut end = max_bytes;
    while end > 0 && !s.is_char_boundary(end) {
        end -= 1;
    }
    &s[..end]
}

fn load_gitignore_patterns(canonical_root: &Path) -> Vec<GitignoreRule> {
    let path = canonical_root.join(".gitignore");
    let Ok(sym_meta) = fs::symlink_metadata(&path) else {
        return Vec::new();
    };
    if is_symlink_or_reparse(&sym_meta) || !sym_meta.is_file() {
        return Vec::new();
    }
    let Ok(raw) = fs::read_to_string(&path) else {
        return Vec::new();
    };
    raw.lines()
        .filter_map(|line| {
            let trimmed = line.trim();
            if trimmed.is_empty() || trimmed.starts_with('#') || trimmed.starts_with('!') {
                return None;
            }
            let dir_only = trimmed.ends_with('/');
            let pat = trimmed
                .trim_start_matches('/')
                .trim_end_matches('/')
                .replace('\\', "/")
                .to_ascii_lowercase();
            if pat.is_empty() {
                None
            } else {
                Some(GitignoreRule {
                    pattern: pat,
                    dir_only,
                })
            }
        })
        .collect()
}

struct GitignoreRule {
    pattern: String,
    dir_only: bool,
}

fn matches_gitignore(rules: &[GitignoreRule], rel_posix: &str, name: &str, is_dir: bool) -> bool {
    let rel_lower = rel_posix.to_ascii_lowercase();
    let name_lower = name.to_ascii_lowercase();
    for rule in rules {
        if rule.dir_only && !is_dir {
            continue;
        }
        if rule.pattern.contains('/') {
            if wildcard_match(&rule.pattern, &rel_lower) {
                return true;
            }
        } else if wildcard_match(&rule.pattern, &name_lower)
            || wildcard_match(&format!("**/{}", rule.pattern), &rel_lower)
        {
            return true;
        }
    }
    false
}

fn glob_matches_path(pattern_lower: &str, rel_posix: &str) -> bool {
    let rel_lower = rel_posix.to_ascii_lowercase();
    if !pattern_lower.contains('/') {
        let filename = rel_lower.rsplit('/').next().unwrap_or(&rel_lower);
        wildcard_match(pattern_lower, filename) || wildcard_match(pattern_lower, &rel_lower)
    } else {
        wildcard_match(pattern_lower, &rel_lower)
    }
}

fn wildcard_match(pat: &str, txt: &str) -> bool {
    let pat = pat.as_bytes();
    let txt = txt.as_bytes();
    let (mut p, mut t) = (0usize, 0usize);
    let (mut star_p, mut star_t) = (None::<usize>, 0usize);

    while t < txt.len() {
        if p < pat.len() && (pat[p] == b'?' || pat[p] == txt[t]) {
            p += 1;
            t += 1;
        } else if p < pat.len() && pat[p] == b'*' {
            while p < pat.len() && pat[p] == b'*' {
                p += 1;
            }
            star_p = Some(p);
            star_t = t;
        } else if let Some(sp) = star_p {
            star_t += 1;
            t = star_t;
            p = sp;
        } else {
            return false;
        }
    }

    while p < pat.len() && pat[p] == b'*' {
        p += 1;
    }
    p == pat.len()
}

fn is_symlink_or_reparse(meta: &fs::Metadata) -> bool {
    if meta.file_type().is_symlink() {
        return true;
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0400;
        (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0
    }
    #[cfg(not(windows))]
    {
        false
    }
}

#[cfg(windows)]
fn strip_verbatim(path: PathBuf) -> PathBuf {
    let s = path.to_string_lossy();
    if let Some(rest) = s.strip_prefix(r"\\?\") {
        if !rest.starts_with("UNC\\") {
            return PathBuf::from(rest);
        }
    }
    path
}

#[cfg(not(windows))]
fn strip_verbatim(path: PathBuf) -> PathBuf {
    path
}

fn path_within_root(candidate: &Path, root: &Path) -> bool {
    #[cfg(windows)]
    {
        let cand = candidate
            .to_string_lossy()
            .replace('\\', "/")
            .to_ascii_lowercase();
        let root_str = root
            .to_string_lossy()
            .replace('\\', "/")
            .to_ascii_lowercase();
        let trimmed = root_str.trim_end_matches('/');
        cand == trimmed || cand.starts_with(&format!("{trimmed}/"))
    }
    #[cfg(not(windows))]
    {
        candidate.starts_with(root)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    fn make_profile_with_workspace(
        root: &Path,
        approval_mode: LocalApprovalMode,
        read_only: bool,
    ) -> ServerProfile {
        let mut profile = ServerProfile::default_local_dev();
        profile.local_approval_mode = approval_mode;
        profile.mounted_workspaces.push(MountedWorkspace {
            id: "ws_test".to_string(),
            label: "test-repo".to_string(),
            root_path: root.to_path_buf(),
            read_only,
            allow_dotenv: false,
        });
        profile
    }

    fn make_ctx(profile: &ServerProfile, mdm: &MdmPolicy) -> FsPolicyContext {
        FsPolicyContext::from_profile(profile, mdm, "ws_test", None, None, None).unwrap()
    }

    #[test]
    fn list_search_read_write_patch_undo_round_trip_under_auto_approve() {
        let dir = TempDir::new().unwrap();
        fs::create_dir_all(dir.path().join("src")).unwrap();
        fs::create_dir_all(dir.path().join("node_modules/pkg")).unwrap();
        fs::create_dir_all(dir.path().join(".ssh")).unwrap();
        fs::write(
            dir.path().join("src/lib.rs"),
            "pub fn greet() -> &'static str {\n    \"hello\"\n}\n",
        )
        .unwrap();
        fs::write(dir.path().join("node_modules/pkg/index.js"), "ignored").unwrap();
        fs::write(dir.path().join(".ssh/id_rsa"), "PRIVATE KEY").unwrap();
        fs::write(dir.path().join(".env"), "API_KEY=secret").unwrap();
        fs::write(dir.path().join("src/bin.dat"), [0u8, 159, 146, 150]).unwrap();

        let profile =
            make_profile_with_workspace(dir.path(), LocalApprovalMode::AutoApprove, false);
        let mdm = MdmPolicy::default();
        let ctx = make_ctx(&profile, &mdm);
        let undo_store = UndoStore::new();
        let approval_store = ApprovalStore::new();

        // 1. List: returns workspace files, skips node_modules & sensitive entries (.ssh, .env).
        let list_out = local_fs_list(
            &ctx,
            &FsListInput {
                workspace_id: "ws_test".to_string(),
                path: None,
                max_depth: None,
                limit: None,
                include_ignored: false,
                approval: None,
            },
            &approval_store,
        )
        .unwrap();
        let FsToolOutcome::Completed(listed) = list_out else {
            panic!("expected AutoApprove list to complete immediately");
        };
        let listed_paths: Vec<&str> = listed
            .entries
            .iter()
            .map(|e| e.relative_path.as_str())
            .collect();
        assert!(listed_paths.contains(&"src/lib.rs"));
        assert!(!listed_paths.iter().any(|p| p.contains(".ssh")));
        assert!(!listed_paths.iter().any(|p| p.contains(".env")));
        assert!(!listed_paths.iter().any(|p| p.contains("node_modules")));
        assert!(listed.skipped_denied >= 2);

        // 2. Search: finds text match in src/lib.rs, skips binary & sensitive files.
        let search_out = local_fs_search(
            &ctx,
            &FsSearchInput {
                workspace_id: "ws_test".to_string(),
                query: Some("hello".to_string()),
                path: None,
                file_glob: Some("*.rs".to_string()),
                case_sensitive: false,
                max_matches: None,
                approval: None,
            },
            &approval_store,
        )
        .unwrap();
        let FsToolOutcome::Completed(found) = search_out else {
            panic!("expected search completion");
        };
        assert_eq!(found.matches.len(), 1);
        assert_eq!(found.matches[0].relative_path, "src/lib.rs");
        assert_eq!(found.matches[0].line_number, 2);
        assert!(found.matches[0].snippet.contains("hello"));
        assert_eq!(found.matches[0].evidence.relative_path, "src/lib.rs");
        assert_eq!(found.matches[0].evidence.start_line, 2);
        assert_eq!(found.matches[0].evidence.end_line, 2);

        // 3. Read: bounded line range + sha256 + L# evidence metadata.
        let read_out = local_fs_read(
            &ctx,
            &FsReadInput {
                workspace_id: "ws_test".to_string(),
                path: "src/lib.rs".to_string(),
                start_line: Some(1),
                end_line: Some(2),
                max_bytes: None,
                approval: None,
            },
            &approval_store,
        )
        .unwrap();
        let FsToolOutcome::Completed(read_res) = read_out else {
            panic!("expected read completion");
        };
        assert_eq!(read_res.start_line, 1);
        assert_eq!(read_res.end_line, 2);
        assert_eq!(read_res.total_lines, 3);
        assert_eq!(read_res.evidence.relative_path, "src/lib.rs");
        assert_eq!(read_res.evidence.sha256, read_res.sha256);
        assert_eq!(read_res.evidence.start_line, 1);
        assert_eq!(read_res.evidence.end_line, 2);
        let original_sha = read_res.sha256.clone();

        // 4. Patch under AutoApprove: succeeds immediately, returns unified diff + undo token.
        let patch_out = local_fs_patch(
            &ctx,
            &FsPatchInput {
                workspace_id: "ws_test".to_string(),
                path: "src/lib.rs".to_string(),
                edits: vec![PatchEdit {
                    old_text: "\"hello\"".to_string(),
                    new_text: "\"lumen\"".to_string(),
                    replace_all: false,
                }],
                expected_sha256: Some(original_sha.clone()),
                approval: None,
            },
            &undo_store,
            &approval_store,
        )
        .unwrap();
        let FsToolOutcome::Completed(patched) = patch_out else {
            panic!("expected AutoApprove patch to complete");
        };
        assert_eq!(
            patched.approval_mode_applied,
            LocalApprovalMode::AutoApprove
        );
        assert!(
            patched.unified_diff.contains("-\"hello\"")
                || patched.unified_diff.contains("-    \"hello\"")
        );
        assert!(patched.unified_diff.contains("+    \"lumen\""));
        assert_eq!(
            fs::read_to_string(dir.path().join("src/lib.rs")).unwrap(),
            "pub fn greet() -> &'static str {\n    \"lumen\"\n}\n"
        );

        // 5. Undo patch: restores exact original content and digest.
        let undo_res = local_fs_undo(
            &profile,
            &mdm,
            None,
            &FsUndoInput {
                undo_token: Some(patched.undo_token),
            },
            &undo_store,
        )
        .unwrap();
        assert_eq!(undo_res.action, UndoAction::Restored);
        assert_eq!(
            undo_res.restored_sha256.as_deref(),
            Some(original_sha.as_str())
        );
        assert_eq!(
            fs::read_to_string(dir.path().join("src/lib.rs")).unwrap(),
            "pub fn greet() -> &'static str {\n    \"hello\"\n}\n"
        );

        // 6. Write new file in nested subdir + Undo removes newly created file cleanly.
        let write_out = local_fs_write(
            &ctx,
            &FsWriteInput {
                workspace_id: "ws_test".to_string(),
                path: "notes/plan.md".to_string(),
                content: "# Plan\nShip #1120\n".to_string(),
                expected_sha256: None,
                create_only: true,
                approval: None,
            },
            &undo_store,
            &approval_store,
        )
        .unwrap();
        let FsToolOutcome::Completed(written) = write_out else {
            panic!("expected AutoApprove write to complete");
        };
        assert!(written.created);
        assert!(written.unified_diff.contains("--- /dev/null"));
        assert!(dir.path().join("notes/plan.md").exists());

        let undo_new = local_fs_undo(
            &profile,
            &mdm,
            None,
            &FsUndoInput {
                undo_token: Some(written.undo_token),
            },
            &undo_store,
        )
        .unwrap();
        assert_eq!(undo_new.action, UndoAction::RemovedCreatedFile);
        assert!(!dir.path().join("notes/plan.md").exists());
    }

    #[test]
    fn optimistic_concurrency_rejects_stale_expected_sha256() {
        let dir = TempDir::new().unwrap();
        fs::write(dir.path().join("doc.txt"), "version 1\n").unwrap();

        let profile =
            make_profile_with_workspace(dir.path(), LocalApprovalMode::AutoApprove, false);
        let mdm = MdmPolicy::default();
        let ctx = make_ctx(&profile, &mdm);
        let undo_store = UndoStore::new();
        let approval_store = ApprovalStore::new();

        let stale_sha = sha256_hex(b"wrong content");

        let write_err = local_fs_write(
            &ctx,
            &FsWriteInput {
                workspace_id: "ws_test".to_string(),
                path: "doc.txt".to_string(),
                content: "version 2\n".to_string(),
                expected_sha256: Some(stale_sha.clone()),
                create_only: false,
                approval: None,
            },
            &undo_store,
            &approval_store,
        )
        .unwrap_err();
        assert_eq!(write_err.code(), "conflict");

        let patch_err = local_fs_patch(
            &ctx,
            &FsPatchInput {
                workspace_id: "ws_test".to_string(),
                path: "doc.txt".to_string(),
                edits: vec![PatchEdit {
                    old_text: "version 1".to_string(),
                    new_text: "version 2".to_string(),
                    replace_all: false,
                }],
                expected_sha256: Some(stale_sha),
                approval: None,
            },
            &undo_store,
            &approval_store,
        )
        .unwrap_err();
        assert_eq!(patch_err.code(), "conflict");

        // File must remain untouched.
        assert_eq!(
            fs::read_to_string(dir.path().join("doc.txt")).unwrap(),
            "version 1\n"
        );
    }

    #[test]
    fn confirm_writes_and_confirm_all_gate_and_reject_tampered_or_forged_approvals() {
        let dir = TempDir::new().unwrap();
        fs::write(dir.path().join("app.txt"), "initial\n").unwrap();

        let mdm = MdmPolicy::default();
        let undo_store = UndoStore::new();
        let approval_store = ApprovalStore::new();

        // ConfirmWrites: reads auto-run, writes pause with typed ApprovalRequired + diff + args_hash.
        let cw_profile =
            make_profile_with_workspace(dir.path(), LocalApprovalMode::ConfirmWrites, false);
        let cw_ctx = make_ctx(&cw_profile, &mdm);

        let read_out = local_fs_read(
            &cw_ctx,
            &FsReadInput {
                workspace_id: "ws_test".to_string(),
                path: "app.txt".to_string(),
                start_line: None,
                end_line: None,
                max_bytes: None,
                approval: None,
            },
            &approval_store,
        )
        .unwrap();
        assert!(matches!(read_out, FsToolOutcome::Completed(_)));

        let write_req = FsWriteInput {
            workspace_id: "ws_test".to_string(),
            path: "app.txt".to_string(),
            content: "updated\n".to_string(),
            expected_sha256: None,
            create_only: false,
            approval: None,
        };
        let gate_out = local_fs_write(&cw_ctx, &write_req, &undo_store, &approval_store).unwrap();
        let FsToolOutcome::ApprovalRequired(challenge) = gate_out else {
            panic!("expected ApprovalRequired under ConfirmWrites");
        };
        assert_eq!(challenge.approval_mode, LocalApprovalMode::ConfirmWrites);
        assert!(challenge.canonical_path.ends_with("app.txt"));
        assert!(challenge
            .unified_diff
            .as_deref()
            .unwrap_or("")
            .contains("-initial"));
        assert!(challenge
            .unified_diff
            .as_deref()
            .unwrap_or("")
            .contains("+updated"));
        // Zero bytes written while awaiting confirmation.
        assert_eq!(
            fs::read_to_string(dir.path().join("app.txt")).unwrap(),
            "initial\n"
        );

        // Negative (N-4): forged/unconfirmed token is rejected.
        let unconfirmed_err = local_fs_write(
            &cw_ctx,
            &FsWriteInput {
                approval: Some(LocalApprovalToken {
                    approval_id: challenge.approval_id.clone(),
                    args_hash: challenge.args_hash.clone(),
                }),
                ..write_req.clone()
            },
            &undo_store,
            &approval_store,
        )
        .unwrap_err();
        assert_eq!(unconfirmed_err.code(), "approval_invalid");

        // Host confirms the exact challenge.
        let valid_token = approval_store
            .approve(&challenge.approval_id, &challenge.args_hash)
            .unwrap();

        // Negative (N-5): tampered arguments with approved token must fail closed!
        let tampered_err = local_fs_write(
            &cw_ctx,
            &FsWriteInput {
                content: "malicious payload\n".to_string(),
                approval: Some(valid_token.clone()),
                ..write_req.clone()
            },
            &undo_store,
            &approval_store,
        )
        .unwrap_err();
        assert_eq!(tampered_err.code(), "approval_invalid");
        assert_eq!(
            fs::read_to_string(dir.path().join("app.txt")).unwrap(),
            "initial\n"
        );

        // Replaying with exact matching arguments succeeds once.
        let applied_out = local_fs_write(
            &cw_ctx,
            &FsWriteInput {
                approval: Some(valid_token.clone()),
                ..write_req.clone()
            },
            &undo_store,
            &approval_store,
        )
        .unwrap();
        assert!(matches!(applied_out, FsToolOutcome::Completed(_)));
        assert_eq!(
            fs::read_to_string(dir.path().join("app.txt")).unwrap(),
            "updated\n"
        );

        // Negative: single-use token replay is rejected.
        let replay_err = local_fs_write(
            &cw_ctx,
            &FsWriteInput {
                approval: Some(valid_token),
                ..write_req
            },
            &undo_store,
            &approval_store,
        )
        .unwrap_err();
        assert_eq!(replay_err.code(), "approval_invalid");

        // MDM tightening to ConfirmAll gates even read operations (even when profile is AutoApprove).
        let lax_profile =
            make_profile_with_workspace(dir.path(), LocalApprovalMode::AutoApprove, false);
        let strict_mdm = MdmPolicy {
            min_approval_mode: Some(LocalApprovalMode::ConfirmAll),
            ..Default::default()
        };
        let ca_ctx = make_ctx(&lax_profile, &strict_mdm);
        let gated_read = local_fs_read(
            &ca_ctx,
            &FsReadInput {
                workspace_id: "ws_test".to_string(),
                path: "app.txt".to_string(),
                start_line: None,
                end_line: None,
                max_bytes: None,
                approval: None,
            },
            &approval_store,
        )
        .unwrap();
        assert!(matches!(gated_read, FsToolOutcome::ApprovalRequired(_)));
    }

    #[test]
    fn binary_and_oversized_read_bounds_enforced() {
        let dir = TempDir::new().unwrap();
        fs::write(
            dir.path().join("image.png"),
            [0x89, b'P', b'N', b'G', 0x00, 0xff],
        )
        .unwrap();
        let big_text: String = (1..=500)
            .map(|i| format!("line-{i:04}-abcdefghijklmnopqrstuvwxyz0123456789\n"))
            .collect();
        fs::write(dir.path().join("big.log"), &big_text).unwrap();

        let profile =
            make_profile_with_workspace(dir.path(), LocalApprovalMode::AutoApprove, false);
        let mdm = MdmPolicy::default();
        let ctx = make_ctx(&profile, &mdm);
        let approval_store = ApprovalStore::new();

        // Binary file rejected cleanly.
        let bin_err = local_fs_read(
            &ctx,
            &FsReadInput {
                workspace_id: "ws_test".to_string(),
                path: "image.png".to_string(),
                start_line: None,
                end_line: None,
                max_bytes: None,
                approval: None,
            },
            &approval_store,
        )
        .unwrap_err();
        assert_eq!(bin_err.code(), "binary_file_rejected");

        // Small max_bytes cap truncates deterministically on line boundary.
        let bounded = local_fs_read(
            &ctx,
            &FsReadInput {
                workspace_id: "ws_test".to_string(),
                path: "big.log".to_string(),
                start_line: Some(10),
                end_line: Some(400),
                max_bytes: Some(256),
                approval: None,
            },
            &approval_store,
        )
        .unwrap();
        let FsToolOutcome::Completed(res) = bounded else {
            panic!("expected read result");
        };
        assert!(res.truncated);
        assert!(res.bytes_returned <= 256);
        assert_eq!(res.start_line, 10);
        assert!(res.end_line >= 10 && res.end_line < 400);
        assert_eq!(res.total_lines, 500);
    }

    #[test]
    fn negative_traversal_symlink_escape_and_sensitive_paths_denied() {
        let workspace_dir = TempDir::new().unwrap();
        let outside_dir = TempDir::new().unwrap();
        fs::write(outside_dir.path().join("secret.txt"), "OUTSIDE SECRET").unwrap();
        fs::create_dir_all(workspace_dir.path().join(".ssh")).unwrap();
        fs::write(workspace_dir.path().join(".ssh/id_rsa"), "SSH_KEY").unwrap();
        fs::write(workspace_dir.path().join(".env"), "DB_PASS=secret").unwrap();

        // Create symlink / Windows NTFS junction pointing outside workspace root.
        let escape_link = workspace_dir.path().join("escape_link");
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(outside_dir.path(), &escape_link).unwrap();
        }
        #[cfg(windows)]
        {
            let output = std::process::Command::new("cmd")
                .args([
                    "/C",
                    "mklink",
                    "/J",
                    &escape_link.to_string_lossy(),
                    &outside_dir.path().to_string_lossy(),
                ])
                .output()
                .expect("mklink /J failed");
            assert!(output.status.success());
        }

        let profile = make_profile_with_workspace(
            workspace_dir.path(),
            LocalApprovalMode::AutoApprove,
            false,
        );
        let mdm = MdmPolicy::default();
        let ctx = make_ctx(&profile, &mdm);
        let undo_store = UndoStore::new();
        let approval_store = ApprovalStore::new();

        // N-2: ../ traversal denied on read and write.
        let trav_read = local_fs_read(
            &ctx,
            &FsReadInput {
                workspace_id: "ws_test".to_string(),
                path: "../secret.txt".to_string(),
                start_line: None,
                end_line: None,
                max_bytes: None,
                approval: None,
            },
            &approval_store,
        )
        .unwrap_err();
        assert_eq!(trav_read.code(), "path_traversal");

        let trav_write = local_fs_write(
            &ctx,
            &FsWriteInput {
                workspace_id: "ws_test".to_string(),
                path: "../pwned.txt".to_string(),
                content: "nope".to_string(),
                expected_sha256: None,
                create_only: false,
                approval: None,
            },
            &undo_store,
            &approval_store,
        )
        .unwrap_err();
        assert_eq!(trav_write.code(), "path_traversal");

        // N-1: symlink/junction escape denied on read, write, and list.
        let sym_read = local_fs_read(
            &ctx,
            &FsReadInput {
                workspace_id: "ws_test".to_string(),
                path: "escape_link/secret.txt".to_string(),
                start_line: None,
                end_line: None,
                max_bytes: None,
                approval: None,
            },
            &approval_store,
        )
        .unwrap_err();
        assert_eq!(sym_read.code(), "workspace_escape");

        let sym_write = local_fs_write(
            &ctx,
            &FsWriteInput {
                workspace_id: "ws_test".to_string(),
                path: "escape_link/pwned.txt".to_string(),
                content: "nope".to_string(),
                expected_sha256: None,
                create_only: false,
                approval: None,
            },
            &undo_store,
            &approval_store,
        )
        .unwrap_err();
        assert_eq!(sym_write.code(), "workspace_escape");
        assert!(!outside_dir.path().join("pwned.txt").exists());

        // N-3: .ssh and .env denied on read and write.
        for sensitive in [".ssh/id_rsa", ".env"] {
            let err_r = local_fs_read(
                &ctx,
                &FsReadInput {
                    workspace_id: "ws_test".to_string(),
                    path: sensitive.to_string(),
                    start_line: None,
                    end_line: None,
                    max_bytes: None,
                    approval: None,
                },
                &approval_store,
            )
            .unwrap_err();
            assert_eq!(err_r.code(), "sensitive_path_denied");

            let err_w = local_fs_write(
                &ctx,
                &FsWriteInput {
                    workspace_id: "ws_test".to_string(),
                    path: sensitive.to_string(),
                    content: "tampered".to_string(),
                    expected_sha256: None,
                    create_only: false,
                    approval: None,
                },
                &undo_store,
                &approval_store,
            )
            .unwrap_err();
            assert_eq!(err_w.code(), "sensitive_path_denied");
        }

        // Read-only workspace denies write even under AutoApprove.
        let ro_profile =
            make_profile_with_workspace(workspace_dir.path(), LocalApprovalMode::AutoApprove, true);
        let ro_ctx = make_ctx(&ro_profile, &mdm);
        let ro_err = local_fs_write(
            &ro_ctx,
            &FsWriteInput {
                workspace_id: "ws_test".to_string(),
                path: "allowed.txt".to_string(),
                content: "blocked".to_string(),
                expected_sha256: None,
                create_only: false,
                approval: None,
            },
            &undo_store,
            &approval_store,
        )
        .unwrap_err();
        assert_eq!(ro_err.code(), "read_only_workspace");

        // Enterprise MDM AllowLocalExecution=false fails closed.
        let kill_mdm = MdmPolicy {
            allow_local_execution: Some(false),
            ..Default::default()
        };
        let kill_err =
            FsPolicyContext::from_profile(&profile, &kill_mdm, "ws_test", None, None, None)
                .unwrap_err();
        assert_eq!(kill_err.code(), "local_execution_disabled");
    }

    #[test]
    fn patch_approval_gating_ambiguity_and_lifo_undo_stack() {
        let dir = TempDir::new().unwrap();
        fs::write(dir.path().join("code.rs"), "let a = 1;\nlet b = 1;\n").unwrap();

        let profile =
            make_profile_with_workspace(dir.path(), LocalApprovalMode::ConfirmWrites, false);
        let mdm = MdmPolicy::default();
        let ctx = make_ctx(&profile, &mdm);
        let undo_store = UndoStore::new();
        let approval_store = ApprovalStore::new();

        // Ambiguous patch (matches twice without replace_all) fails before approval gate.
        let ambig_err = local_fs_patch(
            &ctx,
            &FsPatchInput {
                workspace_id: "ws_test".to_string(),
                path: "code.rs".to_string(),
                edits: vec![PatchEdit {
                    old_text: "= 1;".to_string(),
                    new_text: "= 2;".to_string(),
                    replace_all: false,
                }],
                expected_sha256: None,
                approval: None,
            },
            &undo_store,
            &approval_store,
        )
        .unwrap_err();
        assert_eq!(ambig_err.code(), "patch_failed");

        // replace_all=true triggers ConfirmWrites ApprovalRequired with unified diff preview.
        let patch_req = FsPatchInput {
            workspace_id: "ws_test".to_string(),
            path: "code.rs".to_string(),
            edits: vec![PatchEdit {
                old_text: "= 1;".to_string(),
                new_text: "= 2;".to_string(),
                replace_all: true,
            }],
            expected_sha256: None,
            approval: None,
        };
        let gate = local_fs_patch(&ctx, &patch_req, &undo_store, &approval_store).unwrap();
        let FsToolOutcome::ApprovalRequired(challenge) = gate else {
            panic!("expected ApprovalRequired for patch under ConfirmWrites");
        };
        assert_eq!(challenge.tool, "local.fs.patch");
        assert!(challenge
            .unified_diff
            .as_deref()
            .unwrap_or("")
            .contains("-let a = 1;"));
        assert!(challenge
            .unified_diff
            .as_deref()
            .unwrap_or("")
            .contains("+let b = 2;"));

        let token = approval_store
            .approve(&challenge.approval_id, &challenge.args_hash)
            .unwrap();
        let applied = local_fs_patch(
            &ctx,
            &FsPatchInput {
                approval: Some(token),
                ..patch_req
            },
            &undo_store,
            &approval_store,
        )
        .unwrap();
        assert!(matches!(applied, FsToolOutcome::Completed(_)));
        assert_eq!(
            fs::read_to_string(dir.path().join("code.rs")).unwrap(),
            "let a = 2;\nlet b = 2;\n"
        );

        // LIFO Undo (undo_token: None) restores previous content cleanly.
        let undone = local_fs_undo(
            &profile,
            &mdm,
            None,
            &FsUndoInput { undo_token: None },
            &undo_store,
        )
        .unwrap();
        assert_eq!(undone.action, UndoAction::Restored);
        assert_eq!(
            fs::read_to_string(dir.path().join("code.rs")).unwrap(),
            "let a = 1;\nlet b = 1;\n"
        );

        // Empty stack returns undo_not_found.
        let empty_err = local_fs_undo(
            &profile,
            &mdm,
            None,
            &FsUndoInput { undo_token: None },
            &undo_store,
        )
        .unwrap_err();
        assert_eq!(empty_err.code(), "undo_not_found");
    }

    #[test]
    fn search_respects_gitignore_skips_binary_and_caps_line_and_list_limits() {
        let dir = TempDir::new().unwrap();
        fs::write(dir.path().join(".gitignore"), "ignored_dir/\n*.log\n").unwrap();
        fs::create_dir_all(dir.path().join("ignored_dir")).unwrap();
        fs::write(dir.path().join("ignored_dir/skip.txt"), "needle\n").unwrap();
        fs::write(dir.path().join("debug.log"), "needle\n").unwrap();
        fs::write(dir.path().join("binary.bin"), b"needle\x00binary").unwrap();
        let long_line = format!("needle {}", "x".repeat(MAX_SEARCH_LINE_CHARS + 120));
        fs::write(dir.path().join("keep.txt"), format!("{long_line}\n")).unwrap();
        fs::write(dir.path().join("extra1.txt"), "a\n").unwrap();
        fs::write(dir.path().join("extra2.txt"), "b\n").unwrap();

        let profile =
            make_profile_with_workspace(dir.path(), LocalApprovalMode::AutoApprove, false);
        let mdm = MdmPolicy::default();
        let ctx = make_ctx(&profile, &mdm);
        let approval_store = ApprovalStore::new();

        let search_out = local_fs_search(
            &ctx,
            &FsSearchInput {
                workspace_id: "ws_test".to_string(),
                query: Some("needle".to_string()),
                path: None,
                file_glob: None,
                case_sensitive: false,
                max_matches: None,
                approval: None,
            },
            &approval_store,
        )
        .unwrap();
        let FsToolOutcome::Completed(found) = search_out else {
            panic!("expected search result");
        };
        assert_eq!(found.matches.len(), 1);
        assert_eq!(found.matches[0].relative_path, "keep.txt");
        assert!(found.matches[0].snippet.ends_with("..."));
        assert!(found.matches[0].snippet.chars().count() <= MAX_SEARCH_LINE_CHARS + 3);
        assert!(found.files_skipped_binary >= 1);

        // List honors explicit entry limit and sets truncated=true.
        let list_out = local_fs_list(
            &ctx,
            &FsListInput {
                workspace_id: "ws_test".to_string(),
                path: None,
                max_depth: Some(2),
                limit: Some(2),
                include_ignored: false,
                approval: None,
            },
            &approval_store,
        )
        .unwrap();
        let FsToolOutcome::Completed(listed) = list_out else {
            panic!("expected list result");
        };
        assert_eq!(listed.entries.len(), 2);
        assert!(listed.truncated);
    }
}
