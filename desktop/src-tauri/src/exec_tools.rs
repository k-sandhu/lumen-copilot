//! Governed, sandboxed local command & code execution (`local.exec`) for Lumen Copilot
//! Desktop (ADR-0045 §4.7, §5, §6.1, §10; Issue #1121).
//!
//! Security & governance invariants enforced on every execution:
//! - **MDM kill-switch (fail-closed):** Denies execution immediately when enterprise MDM
//!   sets `AllowLocalExecution = false` or `DisableLocalExec = true`.
//! - **Configurable posture (sponsor directive, ADR-0045 §5):** Respects
//!   `config.effective_approval_mode(&mdm)` (default `AutoApprove`; tightens to
//!   `ConfirmWrites` / `ConfirmAll` requiring a single-use Rust-minted approval token
//!   bound to canonical `args_hash`) and `config.effective_sandbox_mode(&mdm)` (default
//!   `WorkspaceScoped`; tightens to `OsSandboxed` using macOS Seatbelt `sandbox-exec` or
//!   Windows Job Object resource + UI restrictions, failing closed with
//!   `sandbox_unavailable` rather than silently downgrading).
//! - **Workspace containment:** Resolves `cwd_rel` through `workspace::resolve_within_workspace`
//!   so `..`, symlinks/junctions escaping the root, and sensitive paths (`.ssh`, `.aws`,
//!   `.env`, keychains, etc.) fail closed before any process is spawned.
//! - **Environment scrubbing:** Clears ambient environment and passes only a minimal
//!   allowlist (`PATH`, `HOME`/`USERPROFILE`, `TEMP`/`TMP`, `LANG`, `SYSTEMROOT`/`COMSPEC`),
//!   stripping `AWS_*`, `GITHUB_TOKEN`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
//!   `OPENROUTER_API_KEY`, `DATABASE_URL`, `*_SECRET*`, `*_TOKEN*`, `*_KEY*`, etc.
//! - **Bounded live streaming & Stop kill:** Streams stdout/stderr chunks with a hard
//!   total byte cap (default 256 KiB), enforces wall-clock timeouts, and tracks active
//!   runs in `ExecRegistry` so `cancel_local_exec(call_id)` terminates the entire child
//!   process tree (Windows Job Object `TerminateJobObject` / Unix `killpg`).

use std::collections::{BTreeMap, HashMap};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use thiserror::Error;
use tokio::io::AsyncReadExt;
use tokio::process::Command;
use tokio::sync::oneshot;
use uuid::Uuid;

use crate::config::{
    DesktopConfig, EffectivePosture, LocalApprovalMode, LocalSandboxMode, MdmPolicy,
    MountedWorkspace,
};
use crate::workspace::{resolve_within_workspace, PathCheckOptions, WorkspaceError};

/// Default wall-clock timeout for `local.exec` (120 seconds, ADR-0045 §4.7).
pub const DEFAULT_TIMEOUT_MS: u64 = 120_000;

/// Maximum permitted wall-clock timeout for `local.exec` (300 seconds, ADR-0045 §4.7).
pub const MAX_TIMEOUT_MS: u64 = 300_000;

/// Default combined stdout + stderr capture cap (256 KiB).
pub const DEFAULT_MAX_OUTPUT_BYTES: usize = 256 * 1024;

/// Default TTL for single-use Rust-minted local approval tokens (300 seconds, ADR-0045 §4.7).
pub const DEFAULT_APPROVAL_TTL_SECS: u64 = 300;

/// Default grace period on Unix between SIGTERM and SIGKILL when stopping a process group.
pub const DEFAULT_KILL_GRACE_MS: u64 = 500;

/// Maximum active processes allowed in a Windows `OsSandboxed` Job Object.
#[cfg(windows)]
const OS_SANDBOX_MAX_ACTIVE_PROCESSES: u32 = 32;

/// Maximum aggregate committed memory (1 GiB) allowed in a Windows `OsSandboxed` Job Object.
#[cfg(windows)]
const OS_SANDBOX_MAX_JOB_MEMORY_BYTES: usize = 1024 * 1024 * 1024;

/// Read buffer size per stdout/stderr chunk read.
const STREAM_READ_BUF_BYTES: usize = 8 * 1024;

/// Baseline allowlisted environment variable names (matched ASCII case-insensitively).
const DEFAULT_ENV_ALLOWLIST: &[&str] = &[
    // Cross-platform safe runtime & locale variables.
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "NO_COLOR",
    // Windows system essentials required for cmd.exe / native tools to launch.
    "USERPROFILE",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "SYSTEMDRIVE",
    "OS",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
];

/// Typed errors for governed local command execution.
#[derive(Debug, Error, PartialEq, Eq)]
pub enum ExecError {
    #[error("local_exec_disabled: {0}")]
    DisabledByPolicy(String),
    #[error("workspace_not_found: {0}")]
    WorkspaceNotFound(String),
    #[error(transparent)]
    Workspace(#[from] WorkspaceError),
    #[error("invalid_cwd: {0}")]
    InvalidCwd(String),
    #[error("invalid_request: {0}")]
    InvalidRequest(String),
    #[error("approval_required: {summary} (risk={risk_tier}, args_hash={args_hash})")]
    ApprovalRequired {
        args_hash: String,
        summary: String,
        risk_tier: String,
    },
    #[error("approval_invalid: {0}")]
    ApprovalInvalid(String),
    #[error("args_hash_mismatch: expected {expected}, actual {actual}")]
    ArgsHashMismatch { expected: String, actual: String },
    #[error("sandbox_unavailable: {0}")]
    SandboxUnavailable(String),
    #[error("duplicate_call_id: active execution already registered for '{0}'")]
    DuplicateCallId(String),
    #[error("spawn_failed: {0}")]
    SpawnFailed(String),
    #[error("io_error: {0}")]
    Io(String),
}

impl ExecError {
    pub const fn code(&self) -> &'static str {
        match self {
            Self::DisabledByPolicy(_) => "local_exec_disabled",
            Self::WorkspaceNotFound(_) => "workspace_not_found",
            Self::Workspace(err) => err.code(),
            Self::InvalidCwd(_) => "invalid_cwd",
            Self::InvalidRequest(_) => "invalid_request",
            Self::ApprovalRequired { .. } => "approval_required",
            Self::ApprovalInvalid(_) => "approval_invalid",
            Self::ArgsHashMismatch { .. } => "args_hash_mismatch",
            Self::SandboxUnavailable(_) => "sandbox_unavailable",
            Self::DuplicateCallId(_) => "duplicate_call_id",
            Self::SpawnFailed(_) => "spawn_failed",
            Self::Io(_) => "io_error",
        }
    }
}

/// Request payload for `local.exec`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LocalExecRequest {
    /// Optional caller-supplied call identifier (used for `cancel_local_exec(call_id)`).
    #[serde(default)]
    pub call_id: Option<String>,
    /// Opaque mounted workspace identifier (`ws_*`).
    pub workspace_id: String,
    /// Relative subdirectory inside the mounted workspace; `None` or `"."` uses workspace root.
    #[serde(default)]
    pub cwd_rel: Option<String>,
    /// Executable program name or path (when `shell_command` is `None`).
    #[serde(default)]
    pub program: String,
    /// Explicit argument vector passed without shell interpolation.
    #[serde(default)]
    pub args: Vec<String>,
    /// Optional explicit shell command executed via `cmd /C` (Windows) or `/bin/sh -c` (Unix).
    #[serde(default)]
    pub shell_command: Option<String>,
    /// Wall-clock timeout in milliseconds (clamped to `1..=MAX_TIMEOUT_MS`).
    #[serde(default)]
    pub timeout_ms: Option<u64>,
    /// Whether outbound network access is requested (default `false`; denied by Seatbelt).
    #[serde(default)]
    pub allow_network: bool,
    /// Single-use Rust-minted approval token required in `ConfirmWrites` / `ConfirmAll` modes.
    #[serde(default)]
    pub approval_token: Option<String>,
    /// Optional explicit environment variable names to pass through in addition to the
    /// minimal safe allowlist.
    #[serde(default)]
    pub extra_env_allowlist: Vec<String>,
    /// Optional canonical `args_hash` supplied by the remote orchestrator to guard against
    /// argument drift/tampering (ADR-0045 N-5).
    #[serde(default)]
    pub expected_args_hash: Option<String>,
}

/// Terminal execution status of a `local.exec` run.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ExecStatus {
    Completed,
    TimedOut,
    Cancelled,
}

/// Reason an in-flight execution was cancelled.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CancelReason {
    UserCancelled,
    Timeout,
    StreamAborted,
}

/// Output stream origin for live `event:code_output` forwarding.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OutputStreamKind {
    Stdout,
    Stderr,
}

/// Live output chunk emitted while a `local.exec` child process is running.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ExecOutputChunk {
    pub call_id: String,
    pub seq: u64,
    pub stream: OutputStreamKind,
    pub text: String,
}

/// Structured summary rendered in the native approval prompt before executing a command
/// in `ConfirmWrites` or `ConfirmAll` mode (AC-1).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LocalExecApprovalPrompt {
    pub workspace_id: String,
    pub workspace_label: String,
    pub cwd_rel: String,
    pub program: String,
    pub args: Vec<String>,
    pub shell_command: Option<String>,
    pub allow_network: bool,
    pub sandbox_mode: LocalSandboxMode,
    pub risk_tier: String,
    pub args_hash: String,
    pub summary: String,
}

/// Single-use host-attested approval grant bound to a specific canonical `args_hash`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ApprovalGrant {
    pub approval_token: String,
    pub args_hash: String,
    pub expires_at_epoch_ms: u64,
    pub summary: String,
}

/// Structured result of a `local.exec` invocation.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LocalExecResult {
    pub call_id: String,
    pub status: ExecStatus,
    pub ok: bool,
    pub exit_code: Option<i32>,
    pub stdout: String,
    pub stderr: String,
    pub truncated: bool,
    pub duration_ms: u64,
    pub args_hash: String,
    pub approval_mode_applied: LocalApprovalMode,
    pub sandbox_mode_applied: LocalSandboxMode,
}

/// Execution resource limits (configurable for unit tests and enterprise tightening).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ExecLimits {
    pub max_output_bytes: usize,
    pub default_timeout_ms: u64,
    pub max_timeout_ms: u64,
    pub kill_grace_ms: u64,
}

impl Default for ExecLimits {
    fn default() -> Self {
        Self {
            max_output_bytes: DEFAULT_MAX_OUTPUT_BYTES,
            default_timeout_ms: DEFAULT_TIMEOUT_MS,
            max_timeout_ms: MAX_TIMEOUT_MS,
            kill_grace_ms: DEFAULT_KILL_GRACE_MS,
        }
    }
}

/// Effective policy & workspace context evaluated by `local.exec` before spawning.
#[derive(Debug, Clone)]
pub struct ExecPolicyContext {
    pub posture: EffectivePosture,
    pub workspaces: Vec<MountedWorkspace>,
    pub extra_denied_globs: Vec<String>,
    pub app_data_dir: Option<PathBuf>,
    pub limits: ExecLimits,
}

impl ExecPolicyContext {
    /// Builds an `ExecPolicyContext` from persisted `DesktopConfig` and immutable `MdmPolicy`,
    /// applying monotonic clamping across user, session, tenant, and MDM posture floors.
    pub fn from_config(
        config: &DesktopConfig,
        mdm: &MdmPolicy,
        session_approval: Option<LocalApprovalMode>,
        session_sandbox: Option<LocalSandboxMode>,
        tenant_approval_floor: Option<LocalApprovalMode>,
        tenant_sandbox_floor: Option<LocalSandboxMode>,
        app_data_dir: Option<PathBuf>,
    ) -> Result<Self, ExecError> {
        let profile = config.active_profile().ok_or_else(|| {
            ExecError::InvalidRequest("no active server profile configured".to_string())
        })?;
        let mut posture = mdm.resolve_effective_posture(
            profile,
            session_approval,
            session_sandbox,
            tenant_approval_floor,
            tenant_sandbox_floor,
        );
        // Cross-check against DesktopConfig monotonic helpers so user + MDM floors always hold.
        posture.effective_approval_mode = posture
            .effective_approval_mode
            .stricter(config.effective_approval_mode(mdm));
        posture.effective_sandbox_mode = posture
            .effective_sandbox_mode
            .stricter(config.effective_sandbox_mode(mdm));

        Ok(Self {
            posture,
            workspaces: profile.mounted_workspaces.clone(),
            extra_denied_globs: mdm.denied_path_globs.clone(),
            app_data_dir,
            limits: ExecLimits::default(),
        })
    }
}

#[derive(Debug)]
struct PendingApproval {
    args_hash: String,
    expires_at: Instant,
}

/// Rust-host registry of single-use approval tokens bound to canonical `args_hash` values.
///
/// Compromised WebView JS cannot forge tokens because grants are only minted by the Rust host
/// (ADR-0045 §2.2, N-4, N-5).
#[derive(Debug, Default)]
pub struct ApprovalRegistry {
    grants: Mutex<HashMap<String, PendingApproval>>,
}

impl ApprovalRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    /// Mints a single-use approval token cryptographically bound to `request`'s canonical
    /// `args_hash`.
    pub fn issue_approval(
        &self,
        request: &LocalExecRequest,
        ttl: Duration,
    ) -> Result<ApprovalGrant, ExecError> {
        validate_command_spec(request)?;
        let args_hash = compute_args_hash(request);
        let summary = summarize_command(request);
        let token = format!(
            "appr_{}{}",
            Uuid::new_v4().simple(),
            Uuid::new_v4().simple()
        );
        let expires_at = Instant::now() + ttl;
        let expires_at_epoch_ms = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .saturating_add(ttl)
            .as_millis() as u64;

        let mut guard = self
            .grants
            .lock()
            .map_err(|_| ExecError::Io("approval registry lock poisoned".to_string()))?;
        prune_expired_approvals(&mut guard);
        guard.insert(
            token.clone(),
            PendingApproval {
                args_hash: args_hash.clone(),
                expires_at,
            },
        );

        Ok(ApprovalGrant {
            approval_token: token,
            args_hash,
            expires_at_epoch_ms,
            summary,
        })
    }

    /// Consumes a single-use approval token, failing closed if missing, expired, reused, or
    /// bound to a different `args_hash`.
    pub fn consume_approval(&self, token: &str, expected_args_hash: &str) -> Result<(), ExecError> {
        let trimmed = token.trim();
        if trimmed.is_empty() {
            return Err(ExecError::ApprovalInvalid(
                "approval token must not be empty".to_string(),
            ));
        }

        let mut guard = self
            .grants
            .lock()
            .map_err(|_| ExecError::Io("approval registry lock poisoned".to_string()))?;
        prune_expired_approvals(&mut guard);

        let entry = guard.remove(trimmed).ok_or_else(|| {
            ExecError::ApprovalInvalid(
                "unknown, expired, or already-consumed approval token".to_string(),
            )
        })?;

        if Instant::now() > entry.expires_at {
            return Err(ExecError::ApprovalInvalid(
                "approval token has expired".to_string(),
            ));
        }
        if !constant_time_eq(entry.args_hash.as_bytes(), expected_args_hash.as_bytes()) {
            return Err(ExecError::ArgsHashMismatch {
                expected: entry.args_hash,
                actual: expected_args_hash.to_string(),
            });
        }
        Ok(())
    }
}

fn prune_expired_approvals(map: &mut HashMap<String, PendingApproval>) {
    let now = Instant::now();
    map.retain(|_, v| v.expires_at > now);
}

/// Registry tracking active `local.exec` invocations by `call_id` so Stop
/// (`event:client_tool_cancel`) can immediately kill the entire process tree.
#[derive(Debug, Default)]
pub struct ExecRegistry {
    active: Mutex<HashMap<String, oneshot::Sender<CancelReason>>>,
}

impl ExecRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    /// Registers a new active execution and returns its cancellation receiver.
    pub fn register(&self, call_id: &str) -> Result<oneshot::Receiver<CancelReason>, ExecError> {
        let mut guard = self
            .active
            .lock()
            .map_err(|_| ExecError::Io("exec registry lock poisoned".to_string()))?;
        if guard.contains_key(call_id) {
            return Err(ExecError::DuplicateCallId(call_id.to_string()));
        }
        let (tx, rx) = oneshot::channel();
        guard.insert(call_id.to_string(), tx);
        Ok(rx)
    }

    /// Signals cancellation for `call_id`, returning `true` if an active run was signalled.
    pub fn cancel(&self, call_id: &str, reason: CancelReason) -> bool {
        let sender = self
            .active
            .lock()
            .ok()
            .and_then(|mut guard| guard.remove(call_id));
        if let Some(tx) = sender {
            let _ = tx.send(reason);
            true
        } else {
            false
        }
    }

    /// Cancels all currently running `local.exec` invocations (e.g. on app shutdown).
    pub fn cancel_all(&self, reason: CancelReason) -> usize {
        let senders: Vec<oneshot::Sender<CancelReason>> = self
            .active
            .lock()
            .ok()
            .map(|mut guard| guard.drain().map(|(_, tx)| tx).collect())
            .unwrap_or_default();
        let count = senders.len();
        for tx in senders {
            let _ = tx.send(reason);
        }
        count
    }

    /// Removes a completed execution from the registry.
    pub fn unregister(&self, call_id: &str) {
        if let Ok(mut guard) = self.active.lock() {
            guard.remove(call_id);
        }
    }

    /// Returns the number of currently tracked active executions.
    pub fn active_count(&self) -> usize {
        self.active.lock().map(|g| g.len()).unwrap_or(0)
    }
}

/// RAII cleanup guard ensuring completed or panicked executions are unregistered.
struct RegistryGuard<'a> {
    registry: &'a ExecRegistry,
    call_id: String,
}

impl Drop for RegistryGuard<'_> {
    fn drop(&mut self) {
        self.registry.unregister(&self.call_id);
    }
}

/// Convenience helper matching the Stop cancellation entry point (`event:client_tool_cancel`).
pub fn cancel_local_exec(registry: &ExecRegistry, call_id: &str) -> bool {
    registry.cancel(call_id, CancelReason::UserCancelled)
}

/// Computes the canonical SHA-256 hex `args_hash` for a `LocalExecRequest`.
///
/// Covers every security-relevant execution parameter (`workspace_id`, normalized `cwd_rel`,
/// `program`, `args`, `shell_command`, `allow_network`) so native approval and server
/// callbacks are cryptographically pinned to exact invocation semantics.
pub fn compute_args_hash(req: &LocalExecRequest) -> String {
    let canonical = serde_json::json!({
        "allow_network": req.allow_network,
        "args": req.args,
        "cwd_rel": normalize_cwd_rel_for_hash(req.cwd_rel.as_deref()),
        "program": req.program,
        "shell_command": req.shell_command,
        "workspace_id": req.workspace_id,
    });
    let serialized = serde_json::to_string(&canonical).unwrap_or_default();
    let digest = Sha256::digest(serialized.as_bytes());
    hex::encode(digest)
}

fn normalize_cwd_rel_for_hash(cwd_rel: Option<&str>) -> &str {
    match cwd_rel.map(str::trim) {
        None | Some("") | Some(".") => ".",
        Some(other) => other,
    }
}

/// Returns `true` if `name` matches any secret/credential environment variable pattern.
pub fn is_secret_env_name(name: &str) -> bool {
    let upper = name.trim().to_ascii_uppercase();
    if upper.is_empty() {
        return false;
    }

    const EXACT_SECRETS: &[&str] = &[
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITLAB_TOKEN",
        "NPM_TOKEN",
        "PYPI_TOKEN",
        "HF_TOKEN",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
        "GEMINI_API_KEY",
        "DATABASE_URL",
        "REDIS_URL",
        "POSTGRES_PASSWORD",
        "PGPASSWORD",
        "MYSQL_PWD",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "DOCKER_PASSWORD",
        "LUMEN_ACCESS_TOKEN",
        "LUMEN_REFRESH_TOKEN",
    ];
    if EXACT_SECRETS.contains(&upper.as_str()) {
        return true;
    }

    const SECRET_PREFIXES: &[&str] = &[
        "AWS_",
        "AZURE_OPENAI_",
        "AZURE_CLIENT_",
        "GCP_",
        "HUGGINGFACE_",
        "LUMEN_SECRET",
        "OPENAI_",
        "ANTHROPIC_",
        "OPENROUTER_",
    ];
    if SECRET_PREFIXES.iter().any(|p| upper.starts_with(p)) {
        return true;
    }

    const SECRET_SUBSTRINGS: &[&str] = &[
        "_SECRET",
        "_TOKEN",
        "_KEY",
        "_PASSWORD",
        "_PASSWD",
        "_CREDENTIAL",
        "_CREDENTIALS",
        "_AUTH",
    ];
    if SECRET_SUBSTRINGS.iter().any(|s| upper.contains(s)) {
        return true;
    }

    matches!(
        upper.as_str(),
        "SECRET" | "TOKEN" | "API_KEY" | "PRIVATE_KEY" | "PASSWORD" | "PASSWD"
    )
}

/// Builds a scrubbed allowlist environment from an arbitrary iterator of `(key, value)` pairs.
///
/// Only baseline OS variables (`PATH`, `HOME`/`USERPROFILE`, `TEMP`/`TMP`, `LANG`,
/// `SYSTEMROOT`/`COMSPEC` on Windows, etc.) and variables explicitly listed in
/// `extra_allowlist` are retained. All secret variables (`AWS_*`, `GITHUB_TOKEN`,
/// `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`, `DATABASE_URL`,
/// `*_SECRET*`, `*_TOKEN*`, `*_KEY*`, etc.) are stripped unless explicitly allowlisted.
pub fn scrubbed_environment_from<I, K, V>(
    vars: I,
    extra_allowlist: &[String],
) -> BTreeMap<String, String>
where
    I: IntoIterator<Item = (K, V)>,
    K: Into<String>,
    V: Into<String>,
{
    let explicit: Vec<String> = extra_allowlist
        .iter()
        .map(|s| s.trim().to_ascii_uppercase())
        .filter(|s| !s.is_empty())
        .collect();

    let mut result = BTreeMap::new();
    for (raw_k, raw_v) in vars {
        let key = raw_k.into();
        let val = raw_v.into();
        let upper = key.to_ascii_uppercase();
        if upper.is_empty() || key.contains('\0') || val.contains('\0') {
            continue;
        }

        let explicitly_allowed = explicit.iter().any(|allowed| allowed == &upper);
        let default_allowed =
            DEFAULT_ENV_ALLOWLIST.contains(&upper.as_str()) && !is_secret_env_name(&upper);

        if explicitly_allowed || default_allowed {
            result.insert(key, val);
        }
    }
    result
}

/// Builds a scrubbed allowlist environment from the current process environment (`std::env::vars`).
pub fn scrubbed_environment(extra_allowlist: &[String]) -> BTreeMap<String, String> {
    scrubbed_environment_from(std::env::vars(), extra_allowlist)
}

/// Inputs for generating a strict macOS Seatbelt (`.sb` / SBPL) sandbox profile.
#[derive(Debug, Clone)]
pub struct SeatbeltProfileConfig<'a> {
    pub workspace_root: &'a Path,
    pub temp_dir: &'a Path,
    pub home_dir: Option<&'a Path>,
    pub read_only_workspace: bool,
    pub allow_network: bool,
    pub allow_dotenv: bool,
}

/// Generates a strict macOS Seatbelt (`sandbox-exec`) SBPL profile string.
///
/// Cross-platform pure function so unit tests verify the generated profile on Windows,
/// Linux, and macOS alike:
/// - Default-deny posture (`(deny default)`).
/// - Restricts filesystem writes exclusively to the mounted workspace (when writable)
///   and the designated temporary directory.
/// - Explicitly denies `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.kube`, `~/.azure`,
///   `~/.config/gcloud`, Keychains, Lumen config/undo dir, and `.env*` (unless opted in).
/// - Denies all network access by default (`(deny network*)`); permits outbound network
///   only when `allow_network == true` (inbound remains denied).
pub fn generate_macos_seatbelt_profile(
    cfg: &SeatbeltProfileConfig<'_>,
) -> Result<String, ExecError> {
    let ws = escape_sbpl_path(cfg.workspace_root)?;
    let tmp = escape_sbpl_path(cfg.temp_dir)?;

    let mut lines = vec![
        "(version 1)".to_string(),
        "(deny default)".to_string(),
        ";; Allow child process execution and basic POSIX/mach runtime primitives".to_string(),
        "(allow process-exec process-fork)".to_string(),
        "(allow signal (target same-sandbox))".to_string(),
        "(allow sysctl-read)".to_string(),
        "(allow mach-lookup (global-name \"com.apple.system.logger\"))".to_string(),
        ";; Allow read-only access to standard OS binaries, runtimes, and device nodes".to_string(),
        "(allow file-read*".to_string(),
        "  (literal \"/\")".to_string(),
        "  (subpath \"/usr\")".to_string(),
        "  (subpath \"/bin\")".to_string(),
        "  (subpath \"/sbin\")".to_string(),
        "  (subpath \"/System/Library\")".to_string(),
        "  (subpath \"/Library/Frameworks\")".to_string(),
        "  (subpath \"/opt/homebrew\")".to_string(),
        "  (subpath \"/private/etc\")".to_string(),
        "  (literal \"/dev/null\")".to_string(),
        "  (literal \"/dev/zero\")".to_string(),
        "  (literal \"/dev/urandom\")".to_string(),
        "  (literal \"/dev/random\")".to_string(),
        "  (literal \"/dev/tty\")".to_string(),
        ")".to_string(),
        "(allow file-write* (literal \"/dev/null\"))".to_string(),
        ";; Workspace root access".to_string(),
        format!("(allow file-read* (subpath \"{ws}\"))"),
    ];

    if cfg.read_only_workspace {
        lines.push(format!("(deny file-write* (subpath \"{ws}\"))"));
    } else {
        lines.push(format!("(allow file-write* (subpath \"{ws}\"))"));
    }

    lines.push(";; Scoped temporary directory access".to_string());
    lines.push(format!(
        "(allow file-read* file-write* (subpath \"{tmp}\"))"
    ));

    lines.push(";; Mandatory sensitive-path denials (ADR-0045 §6.1)".to_string());
    lines.push("(deny file-read* file-write* (subpath \"/Library/Keychains\"))".to_string());
    if let Some(home) = cfg.home_dir {
        let home_str = escape_sbpl_path(home)?;
        for rel in [
            ".ssh",
            ".aws",
            ".gnupg",
            ".kube",
            ".azure",
            ".config/gcloud",
            "Library/Keychains",
            ".lumen-copilot",
        ] {
            let denied = format!("{home_str}/{rel}");
            lines.push(format!(
                "(deny file-read* file-write* (subpath \"{denied}\"))"
            ));
        }
    } else {
        // Fallback regex denials when home directory cannot be resolved.
        lines.push("(deny file-read* file-write* (regex #\"/\\.ssh(/|$)\"))".to_string());
        lines.push("(deny file-read* file-write* (regex #\"/\\.aws(/|$)\"))".to_string());
        lines
            .push("(deny file-read* file-write* (regex #\"/Library/Keychains(/|$)\"))".to_string());
    }

    if !cfg.allow_dotenv {
        lines.push("(deny file-read* file-write* (regex #\"/\\.env($|\\.)\"))".to_string());
    }

    lines.push(";; Network containment (denied by default)".to_string());
    if cfg.allow_network {
        lines.push("(allow network-outbound)".to_string());
        lines.push("(deny network-inbound)".to_string());
    } else {
        lines.push("(deny network*)".to_string());
    }

    Ok(lines.join("\n"))
}

fn escape_sbpl_path(path: &Path) -> Result<String, ExecError> {
    let raw = path.to_string_lossy();
    if raw.contains('\0') || raw.contains('\n') || raw.contains('\r') {
        return Err(ExecError::InvalidRequest(
            "path contains illegal control characters for Seatbelt profile".to_string(),
        ));
    }
    let normalized = raw.replace('\\', "/");
    let escaped = normalized.replace('"', "\\\"");
    Ok(escaped.trim_end_matches('/').to_string())
}

/// Validates policy, workspace containment, and command specification, returning the native
/// approval prompt preview (AC-1).
pub fn build_approval_prompt(
    request: &LocalExecRequest,
    policy: &ExecPolicyContext,
) -> Result<LocalExecApprovalPrompt, ExecError> {
    if !policy.posture.local_execution_allowed {
        return Err(ExecError::DisabledByPolicy(
            "local command execution is disabled by enterprise MDM policy".to_string(),
        ));
    }
    validate_command_spec(request)?;
    let (workspace, cwd_rel_normalized, _cwd_path) =
        resolve_exec_workspace_and_cwd(request, policy)?;

    let args_hash = compute_args_hash(request);
    if let Some(ref expected) = request.expected_args_hash {
        if !constant_time_eq(expected.trim().as_bytes(), args_hash.as_bytes()) {
            return Err(ExecError::ArgsHashMismatch {
                expected: expected.clone(),
                actual: args_hash,
            });
        }
    }

    let risk_tier = if request.allow_network || request.shell_command.is_some() {
        "T3".to_string()
    } else {
        "T2".to_string()
    };

    Ok(LocalExecApprovalPrompt {
        workspace_id: workspace.id.clone(),
        workspace_label: workspace.label.clone(),
        cwd_rel: cwd_rel_normalized,
        program: request.program.clone(),
        args: request.args.clone(),
        shell_command: request.shell_command.clone(),
        allow_network: request.allow_network,
        sandbox_mode: policy.posture.effective_sandbox_mode,
        risk_tier,
        args_hash,
        summary: summarize_command(request),
    })
}

/// Executes a governed `local.exec` request without a streaming callback.
pub async fn run_local_exec(
    request: &LocalExecRequest,
    policy: &ExecPolicyContext,
    registry: &ExecRegistry,
    approvals: &ApprovalRegistry,
) -> Result<LocalExecResult, ExecError> {
    run_local_exec_with_callback(request, policy, registry, approvals, |_| {}).await
}

/// Executes a governed `local.exec` request, invoking `on_chunk` for each live stdout/stderr
/// chunk up to the configured output byte cap.
pub async fn run_local_exec_with_callback<F>(
    request: &LocalExecRequest,
    policy: &ExecPolicyContext,
    registry: &ExecRegistry,
    approvals: &ApprovalRegistry,
    on_chunk: F,
) -> Result<LocalExecResult, ExecError>
where
    F: Fn(ExecOutputChunk) + Send + Sync + 'static,
{
    // 1. Fail-closed enterprise MDM kill-switch (AC-N).
    if !policy.posture.local_execution_allowed {
        return Err(ExecError::DisabledByPolicy(
            "local command execution is disabled by enterprise MDM policy".to_string(),
        ));
    }

    // 2. Validate command syntax and compute canonical args_hash.
    validate_command_spec(request)?;
    let args_hash = compute_args_hash(request);
    if let Some(ref expected) = request.expected_args_hash {
        if !constant_time_eq(expected.trim().as_bytes(), args_hash.as_bytes()) {
            return Err(ExecError::ArgsHashMismatch {
                expected: expected.clone(),
                actual: args_hash,
            });
        }
    }

    // 3. Enforce workspace mount lookup and canonical cwd containment (N-1, N-2, N-3).
    let (workspace, _cwd_rel_norm, cwd_path) = resolve_exec_workspace_and_cwd(request, policy)?;

    // 4. Enforce configurable approval posture (ADR-0045 §5.1).
    let approval_mode = policy.posture.effective_approval_mode;
    match approval_mode {
        LocalApprovalMode::AutoApprove => {
            // Sponsor-mandated default: proceed immediately while keeping full containment,
            // env scrubbing, args_hash, and sandbox enforcement intact.
        }
        LocalApprovalMode::ConfirmWrites | LocalApprovalMode::ConfirmAll => {
            let token =
                request
                    .approval_token
                    .as_deref()
                    .ok_or_else(|| ExecError::ApprovalRequired {
                        args_hash: args_hash.clone(),
                        summary: summarize_command(request),
                        risk_tier: if request.allow_network || request.shell_command.is_some() {
                            "T3".to_string()
                        } else {
                            "T2".to_string()
                        },
                    })?;
            approvals.consume_approval(token, &args_hash)?;
        }
    }

    // 5. Enforce configurable sandbox posture — fail closed on unavailable sandbox (N-12).
    let sandbox_mode = policy.posture.effective_sandbox_mode;
    if sandbox_mode == LocalSandboxMode::Container {
        return Err(ExecError::SandboxUnavailable(
            "container sandbox mode is not available on this host".to_string(),
        ));
    }

    // 6. Resolve execution invocation (program + args, or platform shell wrapper).
    let (exec_program, exec_args) = resolve_invocation(request);

    // 7. Build scrubbed allowlist environment (AC-2).
    let env_map = scrubbed_environment(&request.extra_env_allowlist);

    // 8. Register active execution in ExecRegistry so Stop (`cancel_local_exec`) can kill it.
    let call_id = request
        .call_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
        .unwrap_or_else(|| format!("exec_{}", Uuid::new_v4().simple()));
    let mut cancel_rx = registry.register(&call_id)?;
    let _registry_guard = RegistryGuard {
        registry,
        call_id: call_id.clone(),
    };

    // 9. Prepare OS-specific command & sandbox driver.
    let mut cmd = build_sandboxed_command(
        &exec_program,
        &exec_args,
        &cwd_path,
        workspace,
        request.allow_network,
        sandbox_mode,
        &env_map,
    )?;

    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);

    #[cfg(windows)]
    let windows_job = platform_windows::create_job_for_mode(sandbox_mode)?;

    let start = Instant::now();
    let mut child = cmd
        .spawn()
        .map_err(|e| ExecError::SpawnFailed(format!("failed to spawn '{exec_program}': {e}")))?;

    let child_pid = child.id();

    #[cfg(windows)]
    {
        if let Some(ref job) = windows_job {
            if let Some(raw_handle) = child.raw_handle() {
                if let Err(err) = job.assign_process(raw_handle) {
                    // Terminate orphan child before propagating error.
                    let _ = child.start_kill();
                    if sandbox_mode == LocalSandboxMode::OsSandboxed {
                        return Err(ExecError::SandboxUnavailable(format!(
                            "failed to assign child process to Windows Job Object: {err}"
                        )));
                    }
                    tracing::warn!(
                        "Windows Job Object assignment skipped in workspace_scoped mode: {err}"
                    );
                }
            } else if sandbox_mode == LocalSandboxMode::OsSandboxed {
                let _ = child.start_kill();
                return Err(ExecError::SandboxUnavailable(
                    "child process handle unavailable for Windows Job Object assignment"
                        .to_string(),
                ));
            }
        }
    }

    // 10. Spawn concurrent bounded stdout/stderr streaming readers.
    let accumulator = Arc::new(OutputAccumulator::new(policy.limits.max_output_bytes));
    let callback: Arc<dyn Fn(ExecOutputChunk) + Send + Sync> = Arc::new(on_chunk);

    let stdout_task = child.stdout.take().map(|reader| {
        spawn_stream_reader(
            reader,
            call_id.clone(),
            OutputStreamKind::Stdout,
            Arc::clone(&accumulator),
            Arc::clone(&callback),
        )
    });
    let stderr_task = child.stderr.take().map(|reader| {
        spawn_stream_reader(
            reader,
            call_id.clone(),
            OutputStreamKind::Stderr,
            Arc::clone(&accumulator),
            Arc::clone(&callback),
        )
    });

    // 11. Race child completion vs wall-clock timeout vs Stop cancellation.
    let timeout_ms = request
        .timeout_ms
        .unwrap_or(policy.limits.default_timeout_ms)
        .clamp(1, policy.limits.max_timeout_ms);
    let timeout_sleep = tokio::time::sleep(Duration::from_millis(timeout_ms));
    tokio::pin!(timeout_sleep);

    let kill_grace = Duration::from_millis(policy.limits.kill_grace_ms);

    let (status, exit_code) = tokio::select! {
        wait_res = child.wait() => {
            match wait_res {
                Ok(exit_status) => (ExecStatus::Completed, exit_status.code()),
                Err(err) => return Err(ExecError::Io(format!("wait on child process failed: {err}"))),
            }
        }
        _ = &mut cancel_rx => {
            terminate_process_tree(
                &mut child,
                child_pid,
                #[cfg(windows)]
                windows_job.as_ref(),
                kill_grace,
            ).await;
            (ExecStatus::Cancelled, None)
        }
        () = &mut timeout_sleep => {
            terminate_process_tree(
                &mut child,
                child_pid,
                #[cfg(windows)]
                windows_job.as_ref(),
                kill_grace,
            ).await;
            (ExecStatus::TimedOut, None)
        }
    };

    // 12. Drain/join stdout & stderr reader tasks cleanly (bounded on cancel/timeout so
    // an escaped pipe handle can never stall shutdown).
    let drain_timeout = if status == ExecStatus::Completed {
        Duration::from_secs(5)
    } else {
        Duration::from_millis(500)
    };
    await_reader_task(stdout_task, drain_timeout).await;
    await_reader_task(stderr_task, drain_timeout).await;

    let (stdout, stderr, truncated) = accumulator.snapshot();
    let duration_ms = start.elapsed().as_millis() as u64;
    let ok = status == ExecStatus::Completed && exit_code == Some(0);

    Ok(LocalExecResult {
        call_id,
        status,
        ok,
        exit_code,
        stdout,
        stderr,
        truncated,
        duration_ms,
        args_hash,
        approval_mode_applied: approval_mode,
        sandbox_mode_applied: sandbox_mode,
    })
}

fn validate_command_spec(req: &LocalExecRequest) -> Result<(), ExecError> {
    if req.workspace_id.trim().is_empty() {
        return Err(ExecError::InvalidRequest(
            "workspace_id must not be empty".to_string(),
        ));
    }

    let has_shell = req
        .shell_command
        .as_deref()
        .is_some_and(|s| !s.trim().is_empty());
    let has_program = !req.program.trim().is_empty();

    if !has_shell && !has_program {
        return Err(ExecError::InvalidRequest(
            "either program or shell_command must be specified".to_string(),
        ));
    }
    if has_shell && has_program {
        return Err(ExecError::InvalidRequest(
            "specify either program or shell_command, not both".to_string(),
        ));
    }
    if req.program.contains('\0') {
        return Err(ExecError::InvalidRequest(
            "program must not contain NUL bytes".to_string(),
        ));
    }
    if req.args.iter().any(|a| a.contains('\0')) {
        return Err(ExecError::InvalidRequest(
            "args must not contain NUL bytes".to_string(),
        ));
    }
    if let Some(ref sc) = req.shell_command {
        if sc.contains('\0') {
            return Err(ExecError::InvalidRequest(
                "shell_command must not contain NUL bytes".to_string(),
            ));
        }
    }
    Ok(())
}

fn resolve_exec_workspace_and_cwd<'a>(
    req: &LocalExecRequest,
    policy: &'a ExecPolicyContext,
) -> Result<(&'a MountedWorkspace, String, PathBuf), ExecError> {
    let workspace = policy
        .workspaces
        .iter()
        .find(|w| w.id == req.workspace_id)
        .ok_or_else(|| {
            ExecError::WorkspaceNotFound(format!("workspace '{}' is not mounted", req.workspace_id))
        })?;

    let candidate_cwd = match req.cwd_rel.as_deref() {
        None => ".",
        Some(raw) if raw.trim().is_empty() => ".",
        Some(raw) => raw,
    };

    let opts = PathCheckOptions {
        workspace_read_only: workspace.read_only,
        require_writable: false,
        allow_dotenv: workspace.allow_dotenv,
        app_data_dir: policy.app_data_dir.clone(),
        extra_denied_globs: policy.extra_denied_globs.clone(),
    };

    let resolved = resolve_within_workspace(&workspace.root_path, candidate_cwd, &opts)?;
    if !resolved.exists || !resolved.resolved_path.is_dir() {
        return Err(ExecError::InvalidCwd(format!(
            "working directory '{}' does not exist or is not a directory",
            candidate_cwd
        )));
    }

    let normalized_rel = if resolved.relative_posix_path.is_empty() {
        ".".to_string()
    } else {
        resolved.relative_posix_path
    };

    Ok((workspace, normalized_rel, resolved.resolved_path))
}

fn resolve_invocation(req: &LocalExecRequest) -> (String, Vec<String>) {
    if let Some(ref shell_cmd) = req.shell_command {
        if !shell_cmd.trim().is_empty() {
            #[cfg(windows)]
            {
                return ("cmd".to_string(), vec!["/C".to_string(), shell_cmd.clone()]);
            }
            #[cfg(not(windows))]
            {
                return (
                    "/bin/sh".to_string(),
                    vec!["-c".to_string(), shell_cmd.clone()],
                );
            }
        }
    }
    (req.program.clone(), req.args.clone())
}

fn summarize_command(req: &LocalExecRequest) -> String {
    if let Some(ref shell_cmd) = req.shell_command {
        if !shell_cmd.trim().is_empty() {
            return format!("shell: {}", truncate_for_summary(shell_cmd.trim(), 160));
        }
    }
    let mut parts = vec![req.program.trim().to_string()];
    parts.extend(req.args.iter().cloned());
    truncate_for_summary(&parts.join(" "), 160)
}

fn truncate_for_summary(text: &str, max_chars: usize) -> String {
    let mut out: String = text.chars().take(max_chars).collect();
    if text.chars().count() > max_chars {
        out.push('…');
    }
    out
}

fn build_sandboxed_command(
    program: &str,
    args: &[String],
    cwd: &Path,
    workspace: &MountedWorkspace,
    allow_network: bool,
    sandbox_mode: LocalSandboxMode,
    env_map: &BTreeMap<String, String>,
) -> Result<Command, ExecError> {
    #[cfg(target_os = "macos")]
    let mut cmd = if sandbox_mode == LocalSandboxMode::OsSandboxed {
        let sandbox_exec = Path::new("/usr/bin/sandbox-exec");
        if !sandbox_exec.exists() {
            return Err(ExecError::SandboxUnavailable(
                "/usr/bin/sandbox-exec is not available on this macOS host".to_string(),
            ));
        }
        let home_dir = std::env::var_os("HOME").map(PathBuf::from);
        let temp_dir = std::env::temp_dir();
        let profile = generate_macos_seatbelt_profile(&SeatbeltProfileConfig {
            workspace_root: &workspace.root_path,
            temp_dir: &temp_dir,
            home_dir: home_dir.as_deref(),
            read_only_workspace: workspace.read_only,
            allow_network,
            allow_dotenv: workspace.allow_dotenv,
        })?;
        let mut c = Command::new(sandbox_exec);
        c.arg("-p").arg(profile).arg(program).args(args);
        c
    } else {
        let mut c = Command::new(program);
        c.args(args);
        c
    };

    #[cfg(all(unix, not(target_os = "macos")))]
    let mut cmd = {
        let _ = (workspace, allow_network);
        if sandbox_mode == LocalSandboxMode::OsSandboxed {
            return Err(ExecError::SandboxUnavailable(
                "OS sandbox driver requires macOS Seatbelt or Windows Job Object host".to_string(),
            ));
        }
        let mut c = Command::new(program);
        c.args(args);
        c
    };

    #[cfg(windows)]
    let mut cmd = {
        let _ = (workspace, allow_network, sandbox_mode);
        let mut c = Command::new(program);
        c.args(args);
        // Create without popping up a console window when running from the GUI desktop host.
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        c.creation_flags(CREATE_NO_WINDOW);
        c
    };

    cmd.current_dir(cwd);
    cmd.env_clear();
    cmd.envs(env_map);

    #[cfg(unix)]
    platform_unix::configure_process_group(&mut cmd);

    Ok(cmd)
}

async fn terminate_process_tree(
    child: &mut tokio::process::Child,
    child_pid: Option<u32>,
    #[cfg(windows)] windows_job: Option<&platform_windows::WindowsJobGuard>,
    kill_grace: Duration,
) {
    #[cfg(windows)]
    {
        let _ = kill_grace;
        let terminated_by_job = windows_job.is_some_and(|job| job.terminate().is_ok());
        if !terminated_by_job {
            if let Some(pid) = child_pid {
                platform_windows::taskkill_tree(pid).await;
            }
            let _ = child.start_kill();
        }
        let _ = tokio::time::timeout(Duration::from_secs(2), child.wait()).await;
    }

    #[cfg(unix)]
    {
        if let Some(pid) = child_pid {
            platform_unix::signal_process_group(pid, libc::SIGTERM);
            if tokio::time::timeout(kill_grace, child.wait())
                .await
                .is_err()
            {
                platform_unix::signal_process_group(pid, libc::SIGKILL);
                let _ = child.start_kill();
                let _ = tokio::time::timeout(Duration::from_secs(2), child.wait()).await;
            }
        } else {
            let _ = child.start_kill();
            let _ = tokio::time::timeout(Duration::from_secs(2), child.wait()).await;
        }
    }
}

struct OutputState {
    stdout: Vec<u8>,
    stderr: Vec<u8>,
    total_bytes: usize,
    truncated: bool,
    next_seq: u64,
}

struct OutputAccumulator {
    max_bytes: usize,
    state: Mutex<OutputState>,
}

impl OutputAccumulator {
    fn new(max_bytes: usize) -> Self {
        Self {
            max_bytes,
            state: Mutex::new(OutputState {
                stdout: Vec::new(),
                stderr: Vec::new(),
                total_bytes: 0,
                truncated: false,
                next_seq: 1,
            }),
        }
    }

    /// Appends up to the remaining byte budget and returns an emitted chunk if any bytes
    /// were captured.
    fn push(
        &self,
        call_id: &str,
        stream: OutputStreamKind,
        bytes: &[u8],
    ) -> Option<ExecOutputChunk> {
        if bytes.is_empty() {
            return None;
        }
        let mut guard = self.state.lock().ok()?;
        let remaining = self.max_bytes.saturating_sub(guard.total_bytes);
        if remaining == 0 {
            guard.truncated = true;
            return None;
        }

        let take = bytes.len().min(remaining);
        if take < bytes.len() {
            guard.truncated = true;
        }
        let slice = &bytes[..take];
        match stream {
            OutputStreamKind::Stdout => guard.stdout.extend_from_slice(slice),
            OutputStreamKind::Stderr => guard.stderr.extend_from_slice(slice),
        }
        guard.total_bytes += take;

        let seq = guard.next_seq;
        guard.next_seq += 1;

        Some(ExecOutputChunk {
            call_id: call_id.to_string(),
            seq,
            stream,
            text: String::from_utf8_lossy(slice).into_owned(),
        })
    }

    fn snapshot(&self) -> (String, String, bool) {
        match self.state.lock() {
            Ok(guard) => (
                String::from_utf8_lossy(&guard.stdout).into_owned(),
                String::from_utf8_lossy(&guard.stderr).into_owned(),
                guard.truncated,
            ),
            Err(_) => (String::new(), String::new(), true),
        }
    }
}

fn spawn_stream_reader<R>(
    mut reader: R,
    call_id: String,
    stream: OutputStreamKind,
    accumulator: Arc<OutputAccumulator>,
    callback: Arc<dyn Fn(ExecOutputChunk) + Send + Sync>,
) -> tokio::task::JoinHandle<()>
where
    R: tokio::io::AsyncRead + Unpin + Send + 'static,
{
    tokio::spawn(async move {
        let mut buf = [0u8; STREAM_READ_BUF_BYTES];
        loop {
            match reader.read(&mut buf).await {
                Ok(0) => break,
                Ok(n) => {
                    if let Some(chunk) = accumulator.push(&call_id, stream, &buf[..n]) {
                        callback(chunk);
                    }
                }
                Err(_) => break,
            }
        }
    })
}

async fn await_reader_task(task: Option<tokio::task::JoinHandle<()>>, timeout: Duration) {
    if let Some(mut handle) = task {
        if tokio::time::timeout(timeout, &mut handle).await.is_err() {
            handle.abort();
        }
    }
}

fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (x, y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

#[cfg(windows)]
mod platform_windows {
    use std::ffi::c_void;
    use std::mem::{size_of, zeroed};
    use std::ptr;

    use windows_sys::Win32::Foundation::{CloseHandle, HANDLE};
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectBasicUIRestrictions,
        JobObjectExtendedLimitInformation, SetInformationJobObject, TerminateJobObject,
        JOBOBJECT_BASIC_UI_RESTRICTIONS, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_ACTIVE_PROCESS, JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION,
        JOB_OBJECT_LIMIT_JOB_MEMORY, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        JOB_OBJECT_UILIMIT_DESKTOP, JOB_OBJECT_UILIMIT_DISPLAYSETTINGS,
        JOB_OBJECT_UILIMIT_EXITWINDOWS, JOB_OBJECT_UILIMIT_GLOBALATOMS, JOB_OBJECT_UILIMIT_HANDLES,
        JOB_OBJECT_UILIMIT_READCLIPBOARD, JOB_OBJECT_UILIMIT_SYSTEMPARAMETERS,
        JOB_OBJECT_UILIMIT_WRITECLIPBOARD,
    };

    use super::{
        ExecError, LocalSandboxMode, OS_SANDBOX_MAX_ACTIVE_PROCESSES,
        OS_SANDBOX_MAX_JOB_MEMORY_BYTES,
    };

    /// RAII wrapper around a Windows Job Object handle (`KILL_ON_JOB_CLOSE`).
    pub struct WindowsJobGuard {
        handle: HANDLE,
    }

    // SAFETY: Win32 Job Object handles are kernel objects safe to operate on across threads.
    unsafe impl Send for WindowsJobGuard {}
    unsafe impl Sync for WindowsJobGuard {}

    impl WindowsJobGuard {
        pub fn create(sandbox_mode: LocalSandboxMode) -> Result<Self, String> {
            // SAFETY: Creating an unnamed Job Object with default security descriptor.
            let handle = unsafe { CreateJobObjectW(ptr::null(), ptr::null()) };
            if handle.is_null() {
                return Err(format!(
                    "CreateJobObjectW failed: {}",
                    std::io::Error::last_os_error()
                ));
            }

            let guard = Self { handle };

            // SAFETY: Zero-initialized Win32 struct configured with valid flags and exact byte size.
            let mut ext: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = unsafe { zeroed() };
            let mut flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            if sandbox_mode == LocalSandboxMode::OsSandboxed {
                flags |= JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
                    | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
                    | JOB_OBJECT_LIMIT_JOB_MEMORY;
                ext.BasicLimitInformation.ActiveProcessLimit = OS_SANDBOX_MAX_ACTIVE_PROCESSES;
                ext.JobMemoryLimit = OS_SANDBOX_MAX_JOB_MEMORY_BYTES;
            }
            ext.BasicLimitInformation.LimitFlags = flags;

            let ok = unsafe {
                SetInformationJobObject(
                    guard.handle,
                    JobObjectExtendedLimitInformation,
                    (&raw const ext).cast::<c_void>(),
                    size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
                )
            };
            if ok == 0 {
                return Err(format!(
                    "SetInformationJobObject(ExtendedLimit) failed: {}",
                    std::io::Error::last_os_error()
                ));
            }

            if sandbox_mode == LocalSandboxMode::OsSandboxed {
                let ui = JOBOBJECT_BASIC_UI_RESTRICTIONS {
                    UIRestrictionsClass: JOB_OBJECT_UILIMIT_DESKTOP
                        | JOB_OBJECT_UILIMIT_DISPLAYSETTINGS
                        | JOB_OBJECT_UILIMIT_EXITWINDOWS
                        | JOB_OBJECT_UILIMIT_GLOBALATOMS
                        | JOB_OBJECT_UILIMIT_HANDLES
                        | JOB_OBJECT_UILIMIT_READCLIPBOARD
                        | JOB_OBJECT_UILIMIT_SYSTEMPARAMETERS
                        | JOB_OBJECT_UILIMIT_WRITECLIPBOARD,
                };
                let ui_ok = unsafe {
                    SetInformationJobObject(
                        guard.handle,
                        JobObjectBasicUIRestrictions,
                        (&raw const ui).cast::<c_void>(),
                        size_of::<JOBOBJECT_BASIC_UI_RESTRICTIONS>() as u32,
                    )
                };
                if ui_ok == 0 {
                    return Err(format!(
                        "SetInformationJobObject(BasicUIRestrictions) failed: {}",
                        std::io::Error::last_os_error()
                    ));
                }
            }

            Ok(guard)
        }

        pub fn assign_process(&self, process_handle: *mut c_void) -> Result<(), String> {
            let ok = unsafe { AssignProcessToJobObject(self.handle, process_handle as HANDLE) };
            if ok == 0 {
                return Err(format!(
                    "AssignProcessToJobObject failed: {}",
                    std::io::Error::last_os_error()
                ));
            }
            Ok(())
        }

        pub fn terminate(&self) -> Result<(), String> {
            let ok = unsafe { TerminateJobObject(self.handle, 1) };
            if ok == 0 {
                return Err(format!(
                    "TerminateJobObject failed: {}",
                    std::io::Error::last_os_error()
                ));
            }
            Ok(())
        }
    }

    impl Drop for WindowsJobGuard {
        fn drop(&mut self) {
            if !self.handle.is_null() {
                // SAFETY: Handle is owned exclusively by `WindowsJobGuard` and closed once.
                unsafe {
                    CloseHandle(self.handle);
                }
            }
        }
    }

    pub fn create_job_for_mode(
        sandbox_mode: LocalSandboxMode,
    ) -> Result<Option<WindowsJobGuard>, ExecError> {
        match WindowsJobGuard::create(sandbox_mode) {
            Ok(job) => Ok(Some(job)),
            Err(err) => {
                if sandbox_mode == LocalSandboxMode::OsSandboxed {
                    Err(ExecError::SandboxUnavailable(format!(
                        "Windows Job Object sandbox unavailable: {err}"
                    )))
                } else {
                    tracing::warn!(
                        "Windows Job Object unavailable in workspace_scoped mode: {err}"
                    );
                    Ok(None)
                }
            }
        }
    }

    pub async fn taskkill_tree(pid: u32) {
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        let _ = tokio::process::Command::new("taskkill")
            .args(["/F", "/T", "/PID", &pid.to_string()])
            .creation_flags(CREATE_NO_WINDOW)
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status()
            .await;
    }
}

#[cfg(unix)]
mod platform_unix {
    use tokio::process::Command;

    pub fn configure_process_group(cmd: &mut Command) {
        // SAFETY: `setpgid(0, 0)` is async-signal-safe and isolates the spawned child and all
        // descendants into a dedicated process group so `killpg` kills the entire tree.
        unsafe {
            cmd.pre_exec(|| {
                if libc::setpgid(0, 0) != 0 {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
    }

    pub fn signal_process_group(pid: u32, sig: libc::c_int) {
        if let Ok(pgid) = i32::try_from(pid) {
            // SAFETY: Sends signal to the isolated child process group `pgid`.
            unsafe {
                libc::killpg(pgid, sig);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use tempfile::TempDir;

    fn test_policy_for_dir(
        dir: &Path,
        approval_mode: LocalApprovalMode,
        sandbox_mode: LocalSandboxMode,
        mdm: MdmPolicy,
    ) -> ExecPolicyContext {
        let mut cfg = DesktopConfig::default();
        let profile = cfg.active_profile_mut().unwrap();
        profile.local_approval_mode = approval_mode;
        profile.local_sandbox_mode = sandbox_mode;
        profile.mounted_workspaces.push(MountedWorkspace {
            id: "ws_test".to_string(),
            label: "test-workspace".to_string(),
            root_path: dir.to_path_buf(),
            read_only: false,
            allow_dotenv: false,
        });
        ExecPolicyContext::from_config(&cfg, &mdm, None, None, None, None, None).unwrap()
    }

    fn echo_request(text: &str) -> LocalExecRequest {
        #[cfg(windows)]
        let (program, args) = (
            "cmd".to_string(),
            vec!["/C".to_string(), format!("echo {text}")],
        );
        #[cfg(not(windows))]
        let (program, args) = (
            "/bin/sh".to_string(),
            vec!["-c".to_string(), format!("echo {text}")],
        );

        LocalExecRequest {
            call_id: None,
            workspace_id: "ws_test".to_string(),
            cwd_rel: None,
            program,
            args,
            shell_command: None,
            timeout_ms: Some(15_000),
            allow_network: false,
            approval_token: None,
            extra_env_allowlist: Vec::new(),
            expected_args_hash: None,
        }
    }

    #[tokio::test]
    async fn executes_real_local_command_captures_stdout_stderr_and_exit_code() {
        let dir = TempDir::new().unwrap();
        let sub = dir.path().join("subdir");
        fs::create_dir_all(&sub).unwrap();

        let policy = test_policy_for_dir(
            dir.path(),
            LocalApprovalMode::AutoApprove,
            LocalSandboxMode::WorkspaceScoped,
            MdmPolicy::default(),
        );
        let registry = ExecRegistry::new();
        let approvals = ApprovalRegistry::new();

        #[cfg(windows)]
        let shell_cmd = "echo hello-stdout & echo hello-stderr 1>&2";
        #[cfg(not(windows))]
        let shell_cmd = "echo hello-stdout; echo hello-stderr >&2";

        let req = LocalExecRequest {
            call_id: Some("call_echo_1".to_string()),
            workspace_id: "ws_test".to_string(),
            cwd_rel: Some("subdir".to_string()),
            program: String::new(),
            args: Vec::new(),
            shell_command: Some(shell_cmd.to_string()),
            timeout_ms: Some(15_000),
            allow_network: false,
            approval_token: None,
            extra_env_allowlist: Vec::new(),
            expected_args_hash: None,
        };

        let streamed = Arc::new(Mutex::new(Vec::<ExecOutputChunk>::new()));
        let streamed_clone = Arc::clone(&streamed);

        let res =
            run_local_exec_with_callback(&req, &policy, &registry, &approvals, move |chunk| {
                streamed_clone.lock().unwrap().push(chunk);
            })
            .await
            .expect("local.exec should succeed");

        assert_eq!(res.call_id, "call_echo_1");
        assert_eq!(res.status, ExecStatus::Completed);
        assert!(res.ok);
        assert_eq!(res.exit_code, Some(0));
        assert!(
            res.stdout.contains("hello-stdout"),
            "stdout was: {:?}",
            res.stdout
        );
        assert!(
            res.stderr.contains("hello-stderr"),
            "stderr was: {:?}",
            res.stderr
        );
        assert!(!res.truncated);
        assert_eq!(res.approval_mode_applied, LocalApprovalMode::AutoApprove);
        assert_eq!(res.sandbox_mode_applied, LocalSandboxMode::WorkspaceScoped);
        assert_eq!(registry.active_count(), 0);

        {
            let chunks = streamed.lock().unwrap();
            assert!(!chunks.is_empty(), "expected live streamed output chunks");
            assert!(chunks.iter().any(|c| c.stream == OutputStreamKind::Stdout));
            assert!(chunks.iter().any(|c| c.stream == OutputStreamKind::Stderr));
        }

        // Non-zero exit code is faithfully reported with ok=false.
        let mut fail_req = echo_request("fail");
        fail_req.program.clear();
        fail_req.args.clear();
        fail_req.shell_command = Some("exit 7".to_string());
        let fail_res = run_local_exec(&fail_req, &policy, &registry, &approvals)
            .await
            .expect("non-zero exit returns LocalExecResult");
        assert_eq!(fail_res.status, ExecStatus::Completed);
        assert!(!fail_res.ok);
        assert_eq!(fail_res.exit_code, Some(7));
    }

    #[tokio::test]
    async fn env_scrubbing_strips_injected_secrets_from_child_process() {
        let dir = TempDir::new().unwrap();
        let policy = test_policy_for_dir(
            dir.path(),
            LocalApprovalMode::AutoApprove,
            LocalSandboxMode::WorkspaceScoped,
            MdmPolicy::default(),
        );
        let registry = ExecRegistry::new();
        let approvals = ApprovalRegistry::new();

        // Pure scrubbing unit check covering all required secret patterns.
        let synthetic = vec![
            ("PATH", "/usr/bin"),
            ("HOME", "/Users/alice"),
            ("LANG", "en_US.UTF-8"),
            ("AWS_SECRET_ACCESS_KEY", "aws-super-secret"),
            ("AWS_ACCESS_KEY_ID", "AKIA1234567890"),
            ("GITHUB_TOKEN", "ghp_secret_token"),
            ("OPENAI_API_KEY", "sk-openai-secret"),
            ("ANTHROPIC_API_KEY", "sk-ant-secret"),
            ("OPENROUTER_API_KEY", "sk-or-secret"),
            ("DATABASE_URL", "postgres://user:pass@host/db"),
            ("MY_CUSTOM_SECRET_VALUE", "nope"),
            ("SERVICE_AUTH_TOKEN", "nope"),
            ("SIGNING_PRIVATE_KEY", "nope"),
            ("SAFE_EXTRA_VAR", "allowed-only-when-listed"),
        ];
        let scrubbed = scrubbed_environment_from(synthetic.clone(), &[]);
        assert_eq!(scrubbed.get("PATH").map(String::as_str), Some("/usr/bin"));
        assert_eq!(
            scrubbed.get("HOME").map(String::as_str),
            Some("/Users/alice")
        );
        assert!(!scrubbed.contains_key("AWS_SECRET_ACCESS_KEY"));
        assert!(!scrubbed.contains_key("AWS_ACCESS_KEY_ID"));
        assert!(!scrubbed.contains_key("GITHUB_TOKEN"));
        assert!(!scrubbed.contains_key("OPENAI_API_KEY"));
        assert!(!scrubbed.contains_key("ANTHROPIC_API_KEY"));
        assert!(!scrubbed.contains_key("OPENROUTER_API_KEY"));
        assert!(!scrubbed.contains_key("DATABASE_URL"));
        assert!(!scrubbed.contains_key("MY_CUSTOM_SECRET_VALUE"));
        assert!(!scrubbed.contains_key("SERVICE_AUTH_TOKEN"));
        assert!(!scrubbed.contains_key("SIGNING_PRIVATE_KEY"));
        assert!(!scrubbed.contains_key("SAFE_EXTRA_VAR"));

        // Explicit allowlist allows a designated variable through.
        let with_extra = scrubbed_environment_from(synthetic, &["SAFE_EXTRA_VAR".to_string()]);
        assert_eq!(
            with_extra.get("SAFE_EXTRA_VAR").map(String::as_str),
            Some("allowed-only-when-listed")
        );

        // Live child process test: inject real process env secrets and prove the child
        // process CANNOT read them!
        std::env::set_var("AWS_SECRET_ACCESS_KEY", "lumen_test_aws_secret_999");
        std::env::set_var("OPENAI_API_KEY", "lumen_test_openai_key_999");
        std::env::set_var("GITHUB_TOKEN", "lumen_test_gh_token_999");

        #[cfg(windows)]
        let inspect_cmd =
            "echo AWS=[%AWS_SECRET_ACCESS_KEY%] OPENAI=[%OPENAI_API_KEY%] GH=[%GITHUB_TOKEN%]";
        #[cfg(not(windows))]
        let inspect_cmd =
            "printf 'AWS=[%s] OPENAI=[%s] GH=[%s]\n' \"$AWS_SECRET_ACCESS_KEY\" \"$OPENAI_API_KEY\" \"$GITHUB_TOKEN\"";

        let req = LocalExecRequest {
            call_id: None,
            workspace_id: "ws_test".to_string(),
            cwd_rel: None,
            program: String::new(),
            args: Vec::new(),
            shell_command: Some(inspect_cmd.to_string()),
            timeout_ms: Some(15_000),
            allow_network: false,
            approval_token: None,
            extra_env_allowlist: Vec::new(),
            expected_args_hash: None,
        };

        let res = run_local_exec(&req, &policy, &registry, &approvals)
            .await
            .expect("env inspection child should succeed");

        std::env::remove_var("AWS_SECRET_ACCESS_KEY");
        std::env::remove_var("OPENAI_API_KEY");
        std::env::remove_var("GITHUB_TOKEN");

        assert!(
            !res.stdout.contains("lumen_test_aws_secret_999"),
            "AWS_SECRET_ACCESS_KEY leaked to child stdout: {:?}",
            res.stdout
        );
        assert!(
            !res.stdout.contains("lumen_test_openai_key_999"),
            "OPENAI_API_KEY leaked to child stdout: {:?}",
            res.stdout
        );
        assert!(
            !res.stdout.contains("lumen_test_gh_token_999"),
            "GITHUB_TOKEN leaked to child stdout: {:?}",
            res.stdout
        );
    }

    #[tokio::test]
    async fn enforces_output_byte_cap_and_sets_truncated_flag() {
        let dir = TempDir::new().unwrap();
        let mut policy = test_policy_for_dir(
            dir.path(),
            LocalApprovalMode::AutoApprove,
            LocalSandboxMode::WorkspaceScoped,
            MdmPolicy::default(),
        );
        policy.limits.max_output_bytes = 64;

        let registry = ExecRegistry::new();
        let approvals = ApprovalRegistry::new();

        #[cfg(windows)]
        let noisy_cmd = "for /L %i in (1,1,50) do @echo 0123456789ABCDEF";
        #[cfg(not(windows))]
        let noisy_cmd = "i=0; while [ $i -lt 50 ]; do echo 0123456789ABCDEF; i=$((i+1)); done";

        let req = LocalExecRequest {
            call_id: None,
            workspace_id: "ws_test".to_string(),
            cwd_rel: None,
            program: String::new(),
            args: Vec::new(),
            shell_command: Some(noisy_cmd.to_string()),
            timeout_ms: Some(15_000),
            allow_network: false,
            approval_token: None,
            extra_env_allowlist: Vec::new(),
            expected_args_hash: None,
        };

        let res = run_local_exec(&req, &policy, &registry, &approvals)
            .await
            .expect("capped command should complete cleanly without deadlocking");
        assert_eq!(res.status, ExecStatus::Completed);
        assert!(res.truncated);
        assert!(res.stdout.len() + res.stderr.len() <= 64);
    }

    #[tokio::test]
    async fn enforces_wall_clock_timeout_and_kills_child() {
        let dir = TempDir::new().unwrap();
        let policy = test_policy_for_dir(
            dir.path(),
            LocalApprovalMode::AutoApprove,
            LocalSandboxMode::WorkspaceScoped,
            MdmPolicy::default(),
        );
        let registry = ExecRegistry::new();
        let approvals = ApprovalRegistry::new();

        #[cfg(windows)]
        let sleep_cmd = "ping -n 15 127.0.0.1 >nul";
        #[cfg(not(windows))]
        let sleep_cmd = "sleep 15";

        let req = LocalExecRequest {
            call_id: Some("call_timeout_1".to_string()),
            workspace_id: "ws_test".to_string(),
            cwd_rel: None,
            program: String::new(),
            args: Vec::new(),
            shell_command: Some(sleep_cmd.to_string()),
            timeout_ms: Some(300),
            allow_network: false,
            approval_token: None,
            extra_env_allowlist: Vec::new(),
            expected_args_hash: None,
        };

        let res = run_local_exec(&req, &policy, &registry, &approvals)
            .await
            .expect("timed out command returns TimedOut status");

        assert_eq!(res.status, ExecStatus::TimedOut);
        assert!(!res.ok);
        assert_eq!(res.exit_code, None);
        assert!(
            res.duration_ms < 5_000,
            "timeout kill took too long: {}ms",
            res.duration_ms
        );
        assert_eq!(registry.active_count(), 0);
    }

    #[tokio::test]
    async fn cancel_local_exec_kills_running_process_tree_immediately_n14() {
        let dir = TempDir::new().unwrap();
        let policy = Arc::new(test_policy_for_dir(
            dir.path(),
            LocalApprovalMode::AutoApprove,
            LocalSandboxMode::WorkspaceScoped,
            MdmPolicy::default(),
        ));
        let registry = Arc::new(ExecRegistry::new());
        let approvals = Arc::new(ApprovalRegistry::new());

        // Spawn a parent shell that itself spawns a long-running grandchild process.
        #[cfg(windows)]
        let tree_cmd = "cmd /C \"ping -n 20 127.0.0.1 >nul\"";
        #[cfg(not(windows))]
        let tree_cmd = "/bin/sh -c 'sleep 20' & wait";

        let call_id = "call_stop_tree_1".to_string();
        let req = LocalExecRequest {
            call_id: Some(call_id.clone()),
            workspace_id: "ws_test".to_string(),
            cwd_rel: None,
            program: String::new(),
            args: Vec::new(),
            shell_command: Some(tree_cmd.to_string()),
            timeout_ms: Some(30_000),
            allow_network: false,
            approval_token: None,
            extra_env_allowlist: Vec::new(),
            expected_args_hash: None,
        };

        let reg_for_task = Arc::clone(&registry);
        let pol_for_task = Arc::clone(&policy);
        let appr_for_task = Arc::clone(&approvals);
        let exec_task = tokio::spawn(async move {
            run_local_exec(&req, &pol_for_task, &reg_for_task, &appr_for_task).await
        });

        // Wait until the execution is registered in ExecRegistry, then trigger Stop.
        let mut waited_ms = 0u64;
        while registry.active_count() == 0 && waited_ms < 2_000 {
            tokio::time::sleep(Duration::from_millis(25)).await;
            waited_ms += 25;
        }
        assert_eq!(registry.active_count(), 1);
        tokio::time::sleep(Duration::from_millis(150)).await;

        assert!(cancel_local_exec(&registry, &call_id));

        let res = exec_task
            .await
            .expect("exec task should not panic")
            .expect("cancelled command returns Cancelled status");

        assert_eq!(res.status, ExecStatus::Cancelled);
        assert!(!res.ok);
        assert_eq!(res.exit_code, None);
        assert!(
            res.duration_ms < 5_000,
            "Stop cancellation took too long: {}ms",
            res.duration_ms
        );
        assert_eq!(registry.active_count(), 0);
    }

    #[tokio::test]
    async fn os_sandboxed_executes_under_windows_job_object_controls() {
        #[cfg(windows)]
        {
            let dir = TempDir::new().unwrap();
            let policy = test_policy_for_dir(
                dir.path(),
                LocalApprovalMode::AutoApprove,
                LocalSandboxMode::OsSandboxed,
                MdmPolicy::default(),
            );
            let registry = ExecRegistry::new();
            let approvals = ApprovalRegistry::new();

            let req = echo_request("os-sandboxed-ok");
            let res = run_local_exec(&req, &policy, &registry, &approvals)
                .await
                .expect("Windows OsSandboxed Job Object execution should succeed");
            assert_eq!(res.status, ExecStatus::Completed);
            assert!(res.ok);
            assert!(res.stdout.contains("os-sandboxed-ok"));
            assert_eq!(res.sandbox_mode_applied, LocalSandboxMode::OsSandboxed);
        }
    }

    #[tokio::test]
    async fn denies_cwd_rel_traversal_and_sensitive_dir_fail_closed_n2_n3() {
        let dir = TempDir::new().unwrap();
        let ssh_dir = dir.path().join(".ssh");
        fs::create_dir_all(&ssh_dir).unwrap();

        let policy = test_policy_for_dir(
            dir.path(),
            LocalApprovalMode::AutoApprove,
            LocalSandboxMode::WorkspaceScoped,
            MdmPolicy::default(),
        );
        let registry = ExecRegistry::new();
        let approvals = ApprovalRegistry::new();

        for bad_cwd in ["../", "../../etc", r"..\outside", "%2e%2e", "/etc"] {
            let mut req = echo_request("escape");
            req.cwd_rel = Some(bad_cwd.to_string());
            let err = run_local_exec(&req, &policy, &registry, &approvals)
                .await
                .unwrap_err();
            assert_eq!(
                err.code(),
                "path_traversal",
                "expected path_traversal for cwd_rel='{bad_cwd}', got {err:?}"
            );
        }

        let mut ssh_req = echo_request("ssh");
        ssh_req.cwd_rel = Some(".ssh".to_string());
        let err = run_local_exec(&ssh_req, &policy, &registry, &approvals)
            .await
            .unwrap_err();
        assert_eq!(err.code(), "sensitive_path_denied");
    }

    #[tokio::test]
    async fn confirm_writes_requires_rust_minted_approval_token_matching_args_hash_n4_n5() {
        let dir = TempDir::new().unwrap();
        let policy = test_policy_for_dir(
            dir.path(),
            LocalApprovalMode::ConfirmWrites,
            LocalSandboxMode::WorkspaceScoped,
            MdmPolicy::default(),
        );
        let registry = ExecRegistry::new();
        let approvals = ApprovalRegistry::new();

        let mut req = echo_request("approved-run");

        // 1. Missing approval token fails closed with ApprovalRequired.
        let err = run_local_exec(&req, &policy, &registry, &approvals)
            .await
            .unwrap_err();
        assert_eq!(err.code(), "approval_required");

        // 2. Spoofed WebView token fails closed (N-4).
        req.approval_token = Some("forged-js-token".to_string());
        let spoof_err = run_local_exec(&req, &policy, &registry, &approvals)
            .await
            .unwrap_err();
        assert_eq!(spoof_err.code(), "approval_invalid");

        // 3. Mint real approval for `req`, then tamper with args -> ArgsHashMismatch (N-5).
        let grant = approvals
            .issue_approval(&req, Duration::from_secs(60))
            .unwrap();
        let mut tampered = req.clone();
        tampered.args.push("&& whoami".to_string());
        tampered.approval_token = Some(grant.approval_token);
        let tamper_err = run_local_exec(&tampered, &policy, &registry, &approvals)
            .await
            .unwrap_err();
        assert_eq!(tamper_err.code(), "args_hash_mismatch");

        // 4. Fresh approval matching exact args succeeds once, and replay fails closed!
        let grant2 = approvals
            .issue_approval(&req, Duration::from_secs(60))
            .unwrap();
        req.approval_token = Some(grant2.approval_token.clone());
        let res = run_local_exec(&req, &policy, &registry, &approvals)
            .await
            .expect("approved execution should succeed");
        assert!(res.ok);
        assert_eq!(res.approval_mode_applied, LocalApprovalMode::ConfirmWrites);
        assert_eq!(res.args_hash, grant2.args_hash);

        // Replaying the same single-use approval token must fail closed.
        let replay_err = run_local_exec(&req, &policy, &registry, &approvals)
            .await
            .unwrap_err();
        assert_eq!(replay_err.code(), "approval_invalid");
    }

    #[tokio::test]
    async fn mdm_disable_local_exec_kill_switch_denies_fail_closed() {
        let dir = TempDir::new().unwrap();

        // Test both MDM kill-switch flags (`disable_local_exec = true` and `allow_local_execution = false`).
        for mdm in [
            MdmPolicy {
                disable_local_exec: Some(true),
                ..Default::default()
            },
            MdmPolicy {
                allow_local_execution: Some(false),
                ..Default::default()
            },
        ] {
            let policy = test_policy_for_dir(
                dir.path(),
                LocalApprovalMode::AutoApprove,
                LocalSandboxMode::WorkspaceScoped,
                mdm,
            );
            let registry = ExecRegistry::new();
            let approvals = ApprovalRegistry::new();
            let req = echo_request("should-never-run");

            let err = run_local_exec(&req, &policy, &registry, &approvals)
                .await
                .unwrap_err();
            assert_eq!(err.code(), "local_exec_disabled");

            let prompt_err = build_approval_prompt(&req, &policy).unwrap_err();
            assert_eq!(prompt_err.code(), "local_exec_disabled");
        }
    }

    #[tokio::test]
    async fn container_sandbox_fails_closed_without_silent_downgrade_n12() {
        let dir = TempDir::new().unwrap();
        let mdm = MdmPolicy {
            min_sandbox_mode: Some(LocalSandboxMode::Container),
            ..Default::default()
        };
        let policy = test_policy_for_dir(
            dir.path(),
            LocalApprovalMode::AutoApprove,
            LocalSandboxMode::WorkspaceScoped,
            mdm,
        );
        assert_eq!(
            policy.posture.effective_sandbox_mode,
            LocalSandboxMode::Container
        );

        let registry = ExecRegistry::new();
        let approvals = ApprovalRegistry::new();
        let req = echo_request("no-downgrade");

        let err = run_local_exec(&req, &policy, &registry, &approvals)
            .await
            .unwrap_err();
        assert_eq!(err.code(), "sandbox_unavailable");
    }

    #[test]
    fn generates_strict_macos_seatbelt_profile() {
        let ws = PathBuf::from("/Users/alice/src/lumen-copilot");
        let tmp = PathBuf::from("/var/folders/xx/tmp_exec");
        let home = PathBuf::from("/Users/alice");

        let profile = generate_macos_seatbelt_profile(&SeatbeltProfileConfig {
            workspace_root: &ws,
            temp_dir: &tmp,
            home_dir: Some(&home),
            read_only_workspace: false,
            allow_network: false,
            allow_dotenv: false,
        })
        .expect("valid Seatbelt profile");

        assert!(profile.contains("(version 1)"));
        assert!(profile.contains("(deny default)"));
        assert!(profile.contains("(allow file-read* (subpath \"/Users/alice/src/lumen-copilot\"))"));
        assert!(
            profile.contains("(allow file-write* (subpath \"/Users/alice/src/lumen-copilot\"))")
        );
        assert!(profile
            .contains("(allow file-read* file-write* (subpath \"/var/folders/xx/tmp_exec\"))"));
        assert!(profile.contains("(deny file-read* file-write* (subpath \"/Users/alice/.ssh\"))"));
        assert!(profile.contains("(deny file-read* file-write* (subpath \"/Users/alice/.aws\"))"));
        assert!(profile.contains(
            "(deny file-read* file-write* (subpath \"/Users/alice/Library/Keychains\"))"
        ));
        assert!(profile.contains("(deny file-read* file-write* (subpath \"/Library/Keychains\"))"));
        assert!(profile
            .contains("(deny file-read* file-write* (subpath \"/Users/alice/.lumen-copilot\"))"));
        assert!(profile.contains("(deny network*)"));
        assert!(!profile.contains("(allow network-outbound)"));

        // Read-only workspace + allow_network=true reflects tightened FS and outbound-only network.
        let ro_net_profile = generate_macos_seatbelt_profile(&SeatbeltProfileConfig {
            workspace_root: &ws,
            temp_dir: &tmp,
            home_dir: Some(&home),
            read_only_workspace: true,
            allow_network: true,
            allow_dotenv: true,
        })
        .expect("valid read-only + network Seatbelt profile");

        assert!(ro_net_profile
            .contains("(deny file-write* (subpath \"/Users/alice/src/lumen-copilot\"))"));
        assert!(ro_net_profile.contains("(allow network-outbound)"));
        assert!(ro_net_profile.contains("(deny network-inbound)"));
        assert!(!ro_net_profile.contains("(deny network*)"));
    }

    #[tokio::test]
    async fn respects_config_effective_modes_and_rejects_expected_args_hash_drift_n5() {
        let dir = TempDir::new().unwrap();
        let mut cfg = DesktopConfig::default();
        cfg.active_profile_mut()
            .unwrap()
            .mounted_workspaces
            .push(MountedWorkspace {
                id: "ws_test".to_string(),
                label: "test-workspace".to_string(),
                root_path: dir.path().to_path_buf(),
                read_only: false,
                allow_dotenv: false,
            });

        // Default sponsor posture: AutoApprove + WorkspaceScoped.
        let open_mdm = MdmPolicy::default();
        assert_eq!(
            cfg.effective_approval_mode(&open_mdm),
            LocalApprovalMode::AutoApprove
        );
        assert_eq!(
            cfg.effective_sandbox_mode(&open_mdm),
            LocalSandboxMode::WorkspaceScoped
        );

        // MDM tightening monotonically clamps approval to ConfirmAll.
        let strict_mdm = MdmPolicy {
            min_approval_mode: Some(LocalApprovalMode::ConfirmAll),
            ..Default::default()
        };
        assert_eq!(
            cfg.effective_approval_mode(&strict_mdm),
            LocalApprovalMode::ConfirmAll
        );

        let policy =
            ExecPolicyContext::from_config(&cfg, &strict_mdm, None, None, None, None, None)
                .unwrap();
        let registry = ExecRegistry::new();
        let approvals = ApprovalRegistry::new();

        // Expected args_hash mismatch fails closed even before checking approval.
        let mut req = echo_request("hash-check");
        req.expected_args_hash = Some("0000deadbeef".to_string());
        let err = run_local_exec(&req, &policy, &registry, &approvals)
            .await
            .unwrap_err();
        assert_eq!(err.code(), "args_hash_mismatch");

        // Correct expected_args_hash without approval in ConfirmAll requires approval.
        req.expected_args_hash = Some(compute_args_hash(&req));
        let err = run_local_exec(&req, &policy, &registry, &approvals)
            .await
            .unwrap_err();
        assert_eq!(err.code(), "approval_required");
    }
}
