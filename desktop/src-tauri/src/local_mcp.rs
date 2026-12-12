//! Local `stdio` MCP server host & remote governance bridge (ADR-0012 §6, ADR-0045 §6.2, Issue #1122).
//!
//! Responsibilities owned exclusively by this module inside the Rust desktop host:
//! - Spawning and supervising user-configured local `stdio` MCP server child processes
//!   with scrubbed ambient environments (`env_clear()` + minimal OS vars + explicit
//!   `env_allowlist` + local-only secrets that never leave the workstation).
//! - Newline-delimited JSON-RPC 2.0 MCP lifecycle: `initialize` → `notifications/initialized`
//!   → `tools/list` (paginated) → bounded-timeout `tools/call` → graceful `stop_server` /
//!   `shutdown_all` on app exit.
//! - Strict tool namespacing as `local_mcp:<server_slug>:<tool_name>` with collision-safe
//!   slug validation (`validate_slug`).
//! - ADR-0012 §6 & ADR-0045 risk tier mapping: explicit `readOnlyHint == true` (and not
//!   `destructiveHint == true`) → `T0`; unannotated or write-capable → `T2`.
//! - Local JSON Schema object argument validation BEFORE dispatch (`INV-8`, ADR-0045 N-15).
//! - Governance enforcement honoring `config.effective_approval_mode()` (defaulting to
//!   `LocalApprovalMode::AutoApprove` per sponsor directive, tightening monotonically to
//!   `ConfirmWrites` / `ConfirmAll`) and fail-closed MDM `disable_local_mcp` /
//!   `allow_local_mcp` / `allowed_local_mcp_binaries` kill-switches.
//! - Failure isolation: child crashes, EOFs, protocol faults, and timeouts are converted into
//!   typed `LocalMcpCallResult { ok: false, error_code, message }` and never crash the host.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::Path;
use std::process::Stdio;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use thiserror::Error;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin, ChildStdout, Command};
use tokio::sync::{Mutex, RwLock};
use tokio::task::JoinHandle;
use tokio::time::timeout;

use crate::config::{DesktopConfig, LocalApprovalMode, MdmPolicy};
use crate::keychain::SecretToken;

/// Reserved namespace prefix for desktop-hosted local `stdio` MCP tools (ADR-0045 §6.2).
pub const LOCAL_MCP_NAMESPACE_PREFIX: &str = "local_mcp";

/// MCP protocol version advertised during `initialize`.
pub const MCP_PROTOCOL_VERSION: &str = "2024-11-05";

/// Default timeout for `initialize` and `tools/list` handshakes.
pub const DEFAULT_HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(15);

/// Default per-call wall-clock deadline for `local_mcp:*` tools (ADR-0045 §4.7).
pub const DEFAULT_TOOL_CALL_TIMEOUT: Duration = Duration::from_secs(60);

/// Maximum allowed per-call timeout override (5 minutes).
pub const MAX_TOOL_CALL_TIMEOUT_MS: u64 = 300_000;

/// Minimum allowed per-call timeout override (50 ms — keeps tests snappy while preventing 0ms).
pub const MIN_TOOL_CALL_TIMEOUT_MS: u64 = 50;

/// Graceful EOF wait before escalating to `child.kill()` during stop/shutdown.
const GRACEFUL_SHUTDOWN_TIMEOUT: Duration = Duration::from_millis(500);

/// Maximum size of a single JSON-RPC line accepted from a child MCP server (4 MiB).
pub const MAX_JSONRPC_LINE_BYTES: usize = 4 * 1024 * 1024;

/// Maximum serialized tool result payload accepted before returning a typed error (512 KiB, ADR-0045 §4.6).
pub const MAX_TOOL_RESULT_BYTES: usize = 512 * 1024;

/// Maximum `tools/list` pagination rounds to guard against infinite cursor loops.
const MAX_TOOLS_LIST_PAGES: usize = 20;

/// Reserved slugs rejected to prevent ambiguity with built-in or remote tool namespaces.
const RESERVED_SLUGS: &[&str] = &["local", "mcp", "local_mcp", "system", "lumen"];

/// Typed lifecycle and validation errors for the local `stdio` MCP host.
#[derive(Debug, Error, PartialEq, Eq)]
pub enum LocalMcpError {
    #[error("local MCP is disabled by enterprise MDM policy")]
    DisabledByMdm,
    #[error("local MCP binary '{0}' is not permitted by enterprise MDM AllowedLocalMcpBinaries")]
    BinaryNotAllowedByMdm(String),
    #[error(
        "invalid server slug '{0}': must match ^[a-z0-9][a-z0-9_-]{{0,63}}$ and not be reserved"
    )]
    InvalidSlug(String),
    #[error("invalid tool name '{0}': must be non-empty ASCII [A-Za-z0-9._-] (max 128 chars)")]
    InvalidToolName(String),
    #[error("invalid local MCP server config: {0}")]
    InvalidConfig(String),
    #[error("local MCP server '{0}' is disabled in config")]
    ServerDisabled(String),
    #[error("local MCP server '{0}' is already running")]
    ServerAlreadyRunning(String),
    #[error("local MCP server '{0}' not found")]
    ServerNotFound(String),
    #[error("failed to spawn local MCP server '{slug}': {reason}")]
    SpawnFailed { slug: String, reason: String },
    #[error("local MCP handshake/RPC timed out after {0} ms")]
    Timeout(u64),
    #[error("local MCP protocol error: {0}")]
    ProtocolError(String),
    #[error("local MCP response exceeded maximum allowed size ({0} bytes)")]
    ResponseTooLarge(usize),
    #[error("local MCP child process closed stdio unexpectedly: {0}")]
    ProcessClosed(String),
    #[error("local MCP JSON-RPC error ({code}): {message}")]
    JsonRpcError { code: i64, message: String },
}

impl LocalMcpError {
    pub const fn error_code(&self) -> &'static str {
        match self {
            Self::DisabledByMdm => "local_mcp_disabled_by_mdm",
            Self::BinaryNotAllowedByMdm(_) => "binary_not_allowed_by_mdm",
            Self::InvalidSlug(_) => "invalid_server_slug",
            Self::InvalidToolName(_) => "invalid_tool_name",
            Self::InvalidConfig(_) => "invalid_config",
            Self::ServerDisabled(_) => "server_disabled",
            Self::ServerAlreadyRunning(_) => "server_already_running",
            Self::ServerNotFound(_) => "server_not_found",
            Self::SpawnFailed { .. } => "spawn_failed",
            Self::Timeout(_) => "tool_timeout",
            Self::ProtocolError(_) => "protocol_error",
            Self::ResponseTooLarge(_) => "response_too_large",
            Self::ProcessClosed(_) => "server_crashed",
            Self::JsonRpcError { .. } => "jsonrpc_error",
        }
    }
}

/// Risk tier assigned to a discovered local MCP tool per ADR-0012 §6 & ADR-0045 §6.2.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum LocalMcpRiskTier {
    /// Server explicitly annotated `readOnlyHint: true` (and NOT `destructiveHint: true`).
    T0,
    /// Default for unannotated, write-capable, or destructive local MCP tools.
    T2,
}

impl LocalMcpRiskTier {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::T0 => "T0",
            Self::T2 => "T2",
        }
    }

    /// Maps MCP tool annotations to Lumen risk tiers per ADR-0012 §6:
    /// unknown/unannotated defaults fail-closed to `T2`; only explicitly read-only
    /// AND non-destructive tools map to `T0`.
    pub const fn from_annotations(
        read_only_hint: Option<bool>,
        destructive_hint: Option<bool>,
    ) -> Self {
        if matches!(read_only_hint, Some(true)) && !matches!(destructive_hint, Some(true)) {
            Self::T0
        } else {
            Self::T2
        }
    }
}

/// Determines whether invoking a local MCP tool of `risk_tier` under `mode` requires
/// explicit Rust-attested local user approval (ADR-0045 §5.1).
#[inline]
pub const fn requires_local_approval(risk_tier: LocalMcpRiskTier, mode: LocalApprovalMode) -> bool {
    match mode {
        LocalApprovalMode::AutoApprove => false,
        LocalApprovalMode::ConfirmWrites => !matches!(risk_tier, LocalMcpRiskTier::T0),
        LocalApprovalMode::ConfirmAll => true,
    }
}

const fn default_true() -> bool {
    true
}

/// Persisted user configuration for one local `stdio` MCP server.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LocalMcpServerConfig {
    pub slug: String,
    pub command: String,
    #[serde(default)]
    pub args: Vec<String>,
    /// Explicit host environment variable names allowed to pass through to the child process.
    /// Ambient host secrets outside this list are scrubbed via `env_clear()`.
    #[serde(default)]
    pub env_allowlist: Vec<String>,
    #[serde(default = "default_true")]
    pub enabled: bool,
    /// Optional allowlist of raw tool names exposed by this server. Empty permits all valid
    /// discovered tools; non-empty restricts both discovery and execution strictly to listed names.
    #[serde(default)]
    pub allowed_tools: Vec<String>,
    /// Optional per-call timeout override in milliseconds.
    #[serde(default)]
    pub timeout_ms: Option<u64>,
}

impl LocalMcpServerConfig {
    /// Validates structural invariants before persisting or spawning.
    pub fn validate(&self) -> Result<(), LocalMcpError> {
        validate_slug(&self.slug)?;

        let cmd = self.command.trim();
        if cmd.is_empty() || cmd.contains('\0') {
            return Err(LocalMcpError::InvalidConfig(
                "command must be non-empty and must not contain NUL bytes".to_string(),
            ));
        }

        for arg in &self.args {
            if arg.contains('\0') {
                return Err(LocalMcpError::InvalidConfig(
                    "arguments must not contain NUL bytes".to_string(),
                ));
            }
        }

        for env_key in &self.env_allowlist {
            let trimmed = env_key.trim();
            if trimmed.is_empty() || trimmed.contains('=') || trimmed.contains('\0') {
                return Err(LocalMcpError::InvalidConfig(format!(
                    "invalid env_allowlist entry '{env_key}'"
                )));
            }
        }

        for tool in &self.allowed_tools {
            validate_tool_name(tool)?;
        }

        if let Some(ms) = self.timeout_ms {
            if !(MIN_TOOL_CALL_TIMEOUT_MS..=MAX_TOOL_CALL_TIMEOUT_MS).contains(&ms) {
                return Err(LocalMcpError::InvalidConfig(format!(
                    "timeout_ms must be between {MIN_TOOL_CALL_TIMEOUT_MS} and {MAX_TOOL_CALL_TIMEOUT_MS}"
                )));
            }
        }

        Ok(())
    }

    fn effective_call_timeout(&self, override_timeout: Option<Duration>) -> Duration {
        if let Some(d) = override_timeout {
            return d;
        }
        self.timeout_ms
            .map(|ms| {
                Duration::from_millis(ms.clamp(MIN_TOOL_CALL_TIMEOUT_MS, MAX_TOOL_CALL_TIMEOUT_MS))
            })
            .unwrap_or(DEFAULT_TOOL_CALL_TIMEOUT)
    }
}

/// Validates a local MCP server slug to prevent namespace collisions or injection.
///
/// Must match `^[a-z0-9][a-z0-9_-]{0,63}$` and must not collide with reserved prefixes.
pub fn validate_slug(slug: &str) -> Result<(), LocalMcpError> {
    let bytes = slug.as_bytes();
    if bytes.is_empty() || bytes.len() > 64 {
        return Err(LocalMcpError::InvalidSlug(slug.to_string()));
    }
    if !(bytes[0].is_ascii_lowercase() || bytes[0].is_ascii_digit()) {
        return Err(LocalMcpError::InvalidSlug(slug.to_string()));
    }
    if !bytes
        .iter()
        .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || *b == b'-' || *b == b'_')
    {
        return Err(LocalMcpError::InvalidSlug(slug.to_string()));
    }
    if RESERVED_SLUGS.contains(&slug) {
        return Err(LocalMcpError::InvalidSlug(slug.to_string()));
    }
    Ok(())
}

/// Validates a raw MCP tool name (no `:`, whitespace, control chars, or NUL bytes).
pub fn validate_tool_name(name: &str) -> Result<(), LocalMcpError> {
    let bytes = name.as_bytes();
    if bytes.is_empty() || bytes.len() > 128 {
        return Err(LocalMcpError::InvalidToolName(name.to_string()));
    }
    if !bytes
        .iter()
        .all(|b| b.is_ascii_alphanumeric() || *b == b'-' || *b == b'_' || *b == b'.')
    {
        return Err(LocalMcpError::InvalidToolName(name.to_string()));
    }
    Ok(())
}

/// Builds the canonical namespaced tool identifier `local_mcp:<server_slug>:<tool_name>`.
pub fn namespaced_tool_name(server_slug: &str, tool_name: &str) -> Result<String, LocalMcpError> {
    validate_slug(server_slug)?;
    validate_tool_name(tool_name)?;
    Ok(format!(
        "{LOCAL_MCP_NAMESPACE_PREFIX}:{server_slug}:{tool_name}"
    ))
}

/// Strictly parses `local_mcp:<server_slug>:<tool_name>` into `(server_slug, tool_name)`.
pub fn parse_namespaced_tool(namespaced: &str) -> Result<(&str, &str), LocalMcpError> {
    let mut parts = namespaced.split(':');
    let prefix = parts.next();
    let slug = parts.next();
    let tool = parts.next();
    let extra = parts.next();

    if prefix != Some(LOCAL_MCP_NAMESPACE_PREFIX) || extra.is_some() {
        return Err(LocalMcpError::InvalidToolName(namespaced.to_string()));
    }
    let (Some(slug), Some(tool)) = (slug, tool) else {
        return Err(LocalMcpError::InvalidToolName(namespaced.to_string()));
    };
    validate_slug(slug)?;
    validate_tool_name(tool)?;
    Ok((slug, tool))
}

/// Computes a deterministic SHA-256 hex digest of canonical JSON arguments (recursively sorted keys)
/// matching ADR-0045 `args_hash` binding for approval attestation and audit parity.
pub fn compute_args_hash(args: &Value) -> String {
    let canonical = canonicalize_json(args);
    let serialized = serde_json::to_string(&canonical).unwrap_or_default();
    let digest = Sha256::digest(serialized.as_bytes());
    hex::encode(digest)
}

fn canonicalize_json(value: &Value) -> Value {
    match value {
        Value::Object(map) => {
            let sorted: BTreeMap<String, Value> = map
                .iter()
                .map(|(k, v)| (k.clone(), canonicalize_json(v)))
                .collect();
            let mut out = Map::with_capacity(sorted.len());
            for (k, v) in sorted {
                out.insert(k, v);
            }
            Value::Object(out)
        }
        Value::Array(items) => Value::Array(items.iter().map(canonicalize_json).collect()),
        other => other.clone(),
    }
}

/// Rust-verified local approval attestation bound to `(tool_name, args_hash)`.
///
/// Required when `effective_approval_mode` gates a call (`ConfirmWrites` on `T2` tools, or
/// `ConfirmAll` on any tool).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LocalApprovalAttestation {
    pub tool_name: String,
    pub args_hash: String,
    pub approved: bool,
    pub host_nonce: String,
}

impl LocalApprovalAttestation {
    /// Creates an approved attestation bound to exact tool name and canonical argument hash.
    pub fn approve(
        tool_name: impl Into<String>,
        args: &Value,
        host_nonce: impl Into<String>,
    ) -> Self {
        Self {
            tool_name: tool_name.into(),
            args_hash: compute_args_hash(args),
            approved: true,
            host_nonce: host_nonce.into(),
        }
    }

    /// Creates an explicit denial attestation bound to exact tool name and canonical argument hash.
    pub fn deny(tool_name: impl Into<String>, args: &Value, host_nonce: impl Into<String>) -> Self {
        Self {
            tool_name: tool_name.into(),
            args_hash: compute_args_hash(args),
            approved: false,
            host_nonce: host_nonce.into(),
        }
    }
}

/// Normalized discovered tool metadata held inside `LocalMcpHost`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DiscoveredLocalMcpTool {
    pub server_slug: String,
    pub raw_name: String,
    pub namespaced_name: String,
    pub description: String,
    pub input_schema: Value,
    pub read_only_hint: bool,
    pub destructive_hint: bool,
    pub risk_tier: LocalMcpRiskTier,
}

impl DiscoveredLocalMcpTool {
    /// Converts this discovered tool into the ADR-0045 §4.3 `client_capabilities.local_mcp_tools`
    /// capability entry ready to merge into `SendMessageRequest.client_capabilities`.
    pub fn to_capability(&self) -> LocalMcpToolCapability {
        LocalMcpToolCapability {
            name: self.namespaced_name.clone(),
            description: self.description.clone(),
            json_schema: self.input_schema.clone(),
            read_only_hint: self.read_only_hint,
            risk_tier: self.risk_tier,
        }
    }
}

/// Wire-ready local MCP tool entry for `SendMessageRequest.client_capabilities.local_mcp_tools`
/// (ADR-0045 §4.3).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct LocalMcpToolCapability {
    pub name: String,
    pub description: String,
    pub json_schema: Value,
    pub read_only_hint: bool,
    pub risk_tier: LocalMcpRiskTier,
}

/// Combined capability payload ready to merge into Lumen's `client_capabilities`.
#[derive(Debug, Clone, PartialEq, Default, Serialize, Deserialize)]
pub struct LocalMcpCapabilitiesAdvertisement {
    pub advertised_tools: Vec<String>,
    pub local_mcp_tools: Vec<LocalMcpToolCapability>,
}

/// Runtime lifecycle state of a managed local MCP server.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LocalMcpServerState {
    Running,
    Error,
    Stopped,
}

/// Sanitized status snapshot of a managed local MCP server (never leaks env secrets).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LocalMcpServerStatus {
    pub slug: String,
    pub state: LocalMcpServerState,
    pub server_name: Option<String>,
    pub server_version: Option<String>,
    pub tool_count: usize,
    pub last_error: Option<String>,
}

/// Typed outcome of a local MCP tool call. Failures (policy denial, schema mismatch,
/// approval required, timeout, child crash, protocol fault) ALWAYS return `ok: false`
/// rather than crashing the host (ADR-0012 §7, ADR-0045 N-15).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct LocalMcpCallResult {
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error_code: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub message: Option<String>,
    pub duration_ms: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub risk_tier: Option<LocalMcpRiskTier>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub approval_mode_applied: Option<LocalApprovalMode>,
}

impl LocalMcpCallResult {
    fn success(
        result: Value,
        duration_ms: u64,
        risk_tier: LocalMcpRiskTier,
        approval_mode_applied: LocalApprovalMode,
    ) -> Self {
        Self {
            ok: true,
            result: Some(result),
            error_code: None,
            message: None,
            duration_ms,
            risk_tier: Some(risk_tier),
            approval_mode_applied: Some(approval_mode_applied),
        }
    }

    fn failure(
        error_code: impl Into<String>,
        message: impl Into<String>,
        duration_ms: u64,
        risk_tier: Option<LocalMcpRiskTier>,
        approval_mode_applied: Option<LocalApprovalMode>,
    ) -> Self {
        Self {
            ok: false,
            result: None,
            error_code: Some(error_code.into()),
            message: Some(message.into()),
            duration_ms,
            risk_tier,
            approval_mode_applied,
        }
    }
}

/// Validates tool arguments against the MCP tool's advertised JSON Schema BEFORE dispatch
/// (`INV-8`, ADR-0012 §6, ADR-0045 N-15).
pub fn validate_arguments_against_schema(args: &Value, schema: &Value) -> Result<(), String> {
    if !args.is_object() {
        return Err("tool arguments must be a JSON object".to_string());
    }
    validate_value_against_schema(args, schema, "$")
}

fn validate_value_against_schema(value: &Value, schema: &Value, path: &str) -> Result<(), String> {
    let Some(schema_obj) = schema.as_object() else {
        return Err(format!("{path}: advertised JSON schema must be an object"));
    };

    // 1. `type` check (single string or union array of strings).
    if let Some(type_spec) = schema_obj.get("type") {
        match type_spec {
            Value::String(expected) => {
                if !json_value_matches_type(value, expected) {
                    return Err(format!(
                        "{path}: expected type '{expected}', got {}",
                        json_type_name(value)
                    ));
                }
            }
            Value::Array(allowed_types) => {
                let matches_any = allowed_types
                    .iter()
                    .filter_map(Value::as_str)
                    .any(|expected| json_value_matches_type(value, expected));
                if !matches_any {
                    return Err(format!(
                        "{path}: value of type {} did not match any allowed schema type",
                        json_type_name(value)
                    ));
                }
            }
            _ => {
                return Err(format!("{path}: invalid schema 'type' declaration"));
            }
        }
    }

    // 2. `const` check.
    if let Some(expected_const) = schema_obj.get("const") {
        if value != expected_const {
            return Err(format!("{path}: value must equal const {expected_const}"));
        }
    }

    // 3. `enum` check.
    if let Some(Value::Array(variants)) = schema_obj.get("enum") {
        if !variants.iter().any(|v| v == value) {
            return Err(format!(
                "{path}: value is not one of the allowed enum values"
            ));
        }
    }

    // 4. Type-specific constraints.
    match value {
        Value::String(s) => {
            let char_len = s.chars().count() as u64;
            if let Some(min_len) = schema_obj.get("minLength").and_then(Value::as_u64) {
                if char_len < min_len {
                    return Err(format!(
                        "{path}: string length {char_len} is less than minLength {min_len}"
                    ));
                }
            }
            if let Some(max_len) = schema_obj.get("maxLength").and_then(Value::as_u64) {
                if char_len > max_len {
                    return Err(format!(
                        "{path}: string length {char_len} exceeds maxLength {max_len}"
                    ));
                }
            }
        }
        Value::Number(n) => {
            if let Some(num) = n.as_f64() {
                if let Some(min) = schema_obj.get("minimum").and_then(Value::as_f64) {
                    if num < min {
                        return Err(format!("{path}: number {num} is less than minimum {min}"));
                    }
                }
                if let Some(max) = schema_obj.get("maximum").and_then(Value::as_f64) {
                    if num > max {
                        return Err(format!("{path}: number {num} exceeds maximum {max}"));
                    }
                }
            }
        }
        Value::Array(items) => {
            let len = items.len() as u64;
            if let Some(min_items) = schema_obj.get("minItems").and_then(Value::as_u64) {
                if len < min_items {
                    return Err(format!(
                        "{path}: array length {len} is less than minItems {min_items}"
                    ));
                }
            }
            if let Some(max_items) = schema_obj.get("maxItems").and_then(Value::as_u64) {
                if len > max_items {
                    return Err(format!(
                        "{path}: array length {len} exceeds maxItems {max_items}"
                    ));
                }
            }
            if let Some(item_schema) = schema_obj.get("items") {
                if item_schema.is_object() {
                    for (idx, item) in items.iter().enumerate() {
                        validate_value_against_schema(
                            item,
                            item_schema,
                            &format!("{path}[{idx}]"),
                        )?;
                    }
                }
            }
        }
        Value::Object(obj) => {
            if let Some(Value::Array(required)) = schema_obj.get("required") {
                for req in required {
                    if let Some(req_key) = req.as_str() {
                        if !obj.contains_key(req_key) {
                            return Err(format!("{path}: missing required property '{req_key}'"));
                        }
                    }
                }
            }

            let properties = schema_obj.get("properties").and_then(Value::as_object);
            let allow_additional = schema_obj
                .get("additionalProperties")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let additional_schema = schema_obj
                .get("additionalProperties")
                .filter(|v| v.is_object());

            for (key, prop_val) in obj {
                let child_path = format!("{path}.{key}");
                if let Some(prop_schema) = properties.and_then(|p| p.get(key)) {
                    validate_value_against_schema(prop_val, prop_schema, &child_path)?;
                } else if !allow_additional {
                    return Err(format!(
                        "{path}: unexpected additional property '{key}' (additionalProperties=false)"
                    ));
                } else if let Some(extra_schema) = additional_schema {
                    validate_value_against_schema(prop_val, extra_schema, &child_path)?;
                }
            }
        }
        Value::Null | Value::Bool(_) => {}
    }

    Ok(())
}

fn json_value_matches_type(value: &Value, expected: &str) -> bool {
    match expected {
        "object" => value.is_object(),
        "array" => value.is_array(),
        "string" => value.is_string(),
        "boolean" => value.is_boolean(),
        "null" => value.is_null(),
        "integer" => match value {
            Value::Number(n) => {
                if n.is_i64() || n.is_u64() {
                    true
                } else if let Some(f) = n.as_f64() {
                    f.is_finite() && f.fract() == 0.0
                } else {
                    false
                }
            }
            _ => false,
        },
        "number" => value.is_number(),
        _ => false,
    }
}

fn json_type_name(value: &Value) -> &'static str {
    match value {
        Value::Null => "null",
        Value::Bool(_) => "boolean",
        Value::Number(_) => "number",
        Value::String(_) => "string",
        Value::Array(_) => "array",
        Value::Object(_) => "object",
    }
}

/// Checks MDM `AllowedLocalMcpBinaries` (ADR-0045 §9, Issue #1122 AC-3).
/// Empty list permits all binaries (when MDM allows local MCP); non-empty list fails closed
/// unless `command` matches an allowlisted command/path or `sha256:<hex>` binary digest.
fn check_mdm_binary_allowlist(command: &str, allowed: &[String]) -> Result<(), LocalMcpError> {
    if allowed.is_empty() {
        return Ok(());
    }

    let cmd_trimmed = command.trim();
    let cmd_path = Path::new(cmd_trimmed);
    let cmd_basename = cmd_path.file_name().and_then(|n| n.to_str()).unwrap_or("");
    let cmd_canonical = std::fs::canonicalize(cmd_path).ok();
    let mut cached_sha256: Option<Option<String>> = None;

    for raw_entry in allowed {
        let entry = raw_entry.trim();
        if entry.is_empty() {
            continue;
        }
        if let Some(expected_hex) = entry
            .strip_prefix("sha256:")
            .or_else(|| entry.strip_prefix("SHA256:"))
        {
            let actual = cached_sha256.get_or_insert_with(|| hash_file_sha256(cmd_path));
            if let Some(ref actual_hex) = actual {
                if actual_hex.eq_ignore_ascii_case(expected_hex.trim()) {
                    return Ok(());
                }
            }
            continue;
        }

        let entry_has_sep = entry.contains('/') || entry.contains('\\');
        if entry_has_sep {
            if paths_match(cmd_trimmed, entry) {
                return Ok(());
            }
            if let (Some(ref c_cmd), Ok(c_entry)) = (&cmd_canonical, std::fs::canonicalize(entry)) {
                if c_cmd == &c_entry {
                    return Ok(());
                }
            }
        } else if names_match(cmd_trimmed, entry) || names_match(cmd_basename, entry) {
            return Ok(());
        }
    }

    Err(LocalMcpError::BinaryNotAllowedByMdm(
        cmd_trimmed.to_string(),
    ))
}

fn hash_file_sha256(path: &Path) -> Option<String> {
    let bytes = std::fs::read(path).ok()?;
    Some(hex::encode(Sha256::digest(&bytes)))
}

fn names_match(a: &str, b: &str) -> bool {
    #[cfg(windows)]
    {
        let strip_exe = |s: &str| {
            let lower = s.to_ascii_lowercase();
            lower.strip_suffix(".exe").unwrap_or(&lower).to_string()
        };
        a.eq_ignore_ascii_case(b) || strip_exe(a) == strip_exe(b)
    }
    #[cfg(not(windows))]
    {
        a == b
    }
}

fn paths_match(a: &str, b: &str) -> bool {
    #[cfg(windows)]
    {
        a.replace('\\', "/")
            .eq_ignore_ascii_case(&b.replace('\\', "/"))
    }
    #[cfg(not(windows))]
    {
        a == b
    }
}

/// Active child process and stdio JSON-RPC 2.0 transport state for one server.
struct McpProcessSession {
    child: Child,
    stdin: Option<ChildStdin>,
    stdout: BufReader<ChildStdout>,
    next_id: u64,
    stderr_task: Option<JoinHandle<()>>,
}

impl McpProcessSession {
    async fn send_json(&mut self, value: &Value) -> Result<(), LocalMcpError> {
        let stdin = self
            .stdin
            .as_mut()
            .ok_or_else(|| LocalMcpError::ProcessClosed("stdin already closed".to_string()))?;
        let mut line = serde_json::to_string(value)
            .map_err(|e| LocalMcpError::ProtocolError(e.to_string()))?;
        line.push('\n');
        stdin
            .write_all(line.as_bytes())
            .await
            .map_err(|e| LocalMcpError::ProcessClosed(format!("failed writing to stdin: {e}")))?;
        stdin
            .flush()
            .await
            .map_err(|e| LocalMcpError::ProcessClosed(format!("failed flushing stdin: {e}")))?;
        Ok(())
    }

    async fn send_notification(
        &mut self,
        method: &str,
        params: Option<Value>,
    ) -> Result<(), LocalMcpError> {
        let mut payload = json!({
            "jsonrpc": "2.0",
            "method": method,
        });
        if let Some(p) = params {
            payload["params"] = p;
        }
        self.send_json(&payload).await
    }

    async fn request(
        &mut self,
        method: &str,
        params: Value,
        call_timeout: Duration,
    ) -> Result<Value, LocalMcpError> {
        let id = self.next_id;
        self.next_id = self.next_id.saturating_add(1);

        let req = json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params,
        });

        let timeout_ms = call_timeout.as_millis() as u64;
        timeout(call_timeout, async {
            self.send_json(&req).await?;
            loop {
                let maybe_line = read_bounded_line(&mut self.stdout, MAX_JSONRPC_LINE_BYTES).await?;
                let Some(line) = maybe_line else {
                    return Err(LocalMcpError::ProcessClosed(
                        "EOF reached on child stdout before response".to_string(),
                    ));
                };
                let trimmed = line.trim();
                if trimmed.is_empty() {
                    continue;
                }

                let msg: Value = serde_json::from_str(trimmed).map_err(|e| {
                    LocalMcpError::ProtocolError(format!("invalid JSON-RPC frame from server: {e}"))
                })?;

                let Some(obj) = msg.as_object() else {
                    return Err(LocalMcpError::ProtocolError(
                        "JSON-RPC message must be a JSON object".to_string(),
                    ));
                };

                // Skip unsolicited server-to-client notifications (no `id` or `id: null`).
                let msg_id = obj.get("id");
                if msg_id.is_none() || matches!(msg_id, Some(Value::Null)) {
                    if let Some(notif_method) = obj.get("method").and_then(Value::as_str) {
                        tracing::debug!(
                            method = notif_method,
                            "ignoring unsolicited local MCP server notification"
                        );
                    }
                    continue;
                }

                // If the server sent a reverse JSON-RPC request (`id` + `method`), reply -32601
                // so compliant servers don't hang waiting on us, then continue reading for `id`.
                if obj.get("method").and_then(Value::as_str).is_some() {
                    if let Some(server_req_id) = msg_id.cloned() {
                        let _ = self
                            .send_json(&json!({
                                "jsonrpc": "2.0",
                                "id": server_req_id,
                                "error": {
                                    "code": -32601,
                                    "message": "method not supported by desktop MCP host"
                                }
                            }))
                            .await;
                    }
                    continue;
                }

                let matches_id = match msg_id {
                    Some(Value::Number(n)) => n.as_u64() == Some(id),
                    Some(Value::String(s)) => s == &id.to_string(),
                    _ => false,
                };
                if !matches_id {
                    tracing::debug!(expected_id = id, got = ?msg_id, "ignoring mismatched JSON-RPC response id");
                    continue;
                }

                if let Some(err_val) = obj.get("error").filter(|v| !v.is_null()) {
                    let code = err_val
                        .get("code")
                        .and_then(Value::as_i64)
                        .unwrap_or(-32000);
                    let message = err_val
                        .get("message")
                        .and_then(Value::as_str)
                        .unwrap_or("unknown JSON-RPC error")
                        .to_string();
                    return Err(LocalMcpError::JsonRpcError { code, message });
                }

                return Ok(obj.get("result").cloned().unwrap_or(Value::Null));
            }
        })
        .await
        .map_err(|_| LocalMcpError::Timeout(timeout_ms))?
    }

    async fn terminate_gracefully(&mut self) {
        // Closing stdin signals EOF for well-behaved stdio MCP servers.
        let _ = self.stdin.take();

        if let Ok(Some(_)) = self.child.try_wait() {
            if let Some(handle) = self.stderr_task.take() {
                handle.abort();
            }
            return;
        }

        match timeout(GRACEFUL_SHUTDOWN_TIMEOUT, self.child.wait()).await {
            Ok(_) => {}
            Err(_) => {
                let _ = self.child.kill().await;
                let _ = self.child.wait().await;
            }
        }

        if let Some(handle) = self.stderr_task.take() {
            handle.abort();
        }
    }
}

/// Reads a single newline-delimited UTF-8 line from `reader` while enforcing a strict byte ceiling.
async fn read_bounded_line(
    reader: &mut BufReader<ChildStdout>,
    max_bytes: usize,
) -> Result<Option<String>, LocalMcpError> {
    let mut buf = Vec::with_capacity(256);
    loop {
        let available = reader
            .fill_buf()
            .await
            .map_err(|e| LocalMcpError::ProcessClosed(format!("stdout read error: {e}")))?;
        if available.is_empty() {
            if buf.is_empty() {
                return Ok(None);
            }
            break;
        }

        if let Some(nl_pos) = available.iter().position(|&b| b == b'\n') {
            if buf.len() + nl_pos > max_bytes {
                return Err(LocalMcpError::ResponseTooLarge(max_bytes));
            }
            buf.extend_from_slice(&available[..nl_pos]);
            reader.consume(nl_pos + 1);
            break;
        } else {
            if buf.len() + available.len() > max_bytes {
                return Err(LocalMcpError::ResponseTooLarge(max_bytes));
            }
            let len = available.len();
            buf.extend_from_slice(available);
            reader.consume(len);
        }
    }

    while buf.last() == Some(&b'\r') {
        buf.pop();
    }

    String::from_utf8(buf)
        .map(Some)
        .map_err(|e| LocalMcpError::ProtocolError(format!("non-UTF-8 stdout from MCP server: {e}")))
}

struct ManagedMcpServer {
    config: LocalMcpServerConfig,
    server_name: Option<String>,
    server_version: Option<String>,
    /// Keyed by raw tool name for O(1) lookup.
    tools: HashMap<String, DiscoveredLocalMcpTool>,
    session: Mutex<Option<McpProcessSession>>,
    state: RwLock<LocalMcpServerState>,
    last_error: RwLock<Option<String>>,
}

impl ManagedMcpServer {
    async fn mark_failed(&self, reason: String) {
        *self.state.write().await = LocalMcpServerState::Error;
        *self.last_error.write().await = Some(reason);
        if let Some(mut session) = self.session.lock().await.take() {
            session.terminate_gracefully().await;
        }
    }

    async fn status(&self) -> LocalMcpServerStatus {
        let mut current_state = *self.state.read().await;
        let mut last_err = self.last_error.read().await.clone();

        if current_state == LocalMcpServerState::Running {
            let mut guard = self.session.lock().await;
            if let Some(ref mut sess) = *guard {
                if let Ok(Some(exit_status)) = sess.child.try_wait() {
                    current_state = LocalMcpServerState::Error;
                    let msg = format!("local MCP server exited unexpectedly ({exit_status})");
                    last_err = Some(msg.clone());
                    *self.state.write().await = LocalMcpServerState::Error;
                    *self.last_error.write().await = Some(msg);
                }
            } else {
                current_state = LocalMcpServerState::Stopped;
            }
        }

        LocalMcpServerStatus {
            slug: self.config.slug.clone(),
            state: current_state,
            server_name: self.server_name.clone(),
            server_version: self.server_version.clone(),
            tool_count: self.tools.len(),
            last_error: last_err,
        }
    }
}

/// Manages local `stdio` MCP server processes, tool discovery, capability advertisement,
/// and governed tool invocation inside the Lumen Desktop Rust host.
pub struct LocalMcpHost {
    servers: RwLock<HashMap<String, Arc<ManagedMcpServer>>>,
    handshake_timeout: Duration,
}

impl Default for LocalMcpHost {
    fn default() -> Self {
        Self::new()
    }
}

impl LocalMcpHost {
    pub fn new() -> Self {
        Self {
            servers: RwLock::new(HashMap::new()),
            handshake_timeout: DEFAULT_HANDSHAKE_TIMEOUT,
        }
    }

    /// Creates a host with a custom handshake timeout (useful for tests or slow local startups).
    pub fn with_handshake_timeout(handshake_timeout: Duration) -> Self {
        Self {
            servers: RwLock::new(HashMap::new()),
            handshake_timeout,
        }
    }

    /// Spawns, initializes, and discovers tools from a configured local `stdio` MCP server.
    ///
    /// Enforces MDM `disable_local_mcp` / `allow_local_mcp` / `allowed_local_mcp_binaries`
    /// fail-closed before touching the OS process table.
    pub async fn start_server(
        &self,
        config: LocalMcpServerConfig,
        mdm: &MdmPolicy,
        local_secrets: Option<&HashMap<String, SecretToken>>,
    ) -> Result<LocalMcpServerStatus, LocalMcpError> {
        if !mdm.is_local_mcp_allowed() {
            return Err(LocalMcpError::DisabledByMdm);
        }
        config.validate()?;
        if !config.enabled {
            return Err(LocalMcpError::ServerDisabled(config.slug.clone()));
        }
        check_mdm_binary_allowlist(&config.command, &mdm.allowed_local_mcp_binaries)?;

        {
            let guard = self.servers.read().await;
            if let Some(existing) = guard.get(&config.slug) {
                if *existing.state.read().await == LocalMcpServerState::Running {
                    return Err(LocalMcpError::ServerAlreadyRunning(config.slug.clone()));
                }
            }
        }

        let mut session = spawn_stdio_session(&config, local_secrets)?;

        let handshake_res =
            perform_mcp_handshake(&mut session, &config, self.handshake_timeout).await;
        let (server_name, server_version, discovered_tools) = match handshake_res {
            Ok(data) => data,
            Err(err) => {
                // Always clean up child on failed handshake (zero zombie processes).
                session.terminate_gracefully().await;
                return Err(err);
            }
        };

        let managed = Arc::new(ManagedMcpServer {
            config: config.clone(),
            server_name,
            server_version,
            tools: discovered_tools,
            session: Mutex::new(Some(session)),
            state: RwLock::new(LocalMcpServerState::Running),
            last_error: RwLock::new(None),
        });

        let status = managed.status().await;

        let mut guard = self.servers.write().await;
        if let Some(old) = guard.insert(config.slug.clone(), managed) {
            if let Some(mut old_sess) = old.session.lock().await.take() {
                old_sess.terminate_gracefully().await;
            }
        }

        Ok(status)
    }

    /// Gracefully stops and reaps one local MCP server by slug.
    pub async fn stop_server(&self, slug: &str) -> Result<(), LocalMcpError> {
        validate_slug(slug)?;
        let managed = self
            .servers
            .write()
            .await
            .remove(slug)
            .ok_or_else(|| LocalMcpError::ServerNotFound(slug.to_string()))?;

        *managed.state.write().await = LocalMcpServerState::Stopped;
        if let Some(mut session) = managed.session.lock().await.take() {
            session.terminate_gracefully().await;
        }
        Ok(())
    }

    /// Gracefully stops and reaps ALL running local MCP child processes (invoked on app exit).
    pub async fn shutdown_all(&self) {
        let drained: Vec<Arc<ManagedMcpServer>> = {
            let mut guard = self.servers.write().await;
            guard.drain().map(|(_, v)| v).collect()
        };

        for managed in drained {
            *managed.state.write().await = LocalMcpServerState::Stopped;
            if let Some(mut session) = managed.session.lock().await.take() {
                session.terminate_gracefully().await;
            }
        }
    }

    /// Returns sanitized runtime status snapshots for all registered servers.
    pub async fn list_servers(&self) -> Vec<LocalMcpServerStatus> {
        let servers: Vec<Arc<ManagedMcpServer>> =
            self.servers.read().await.values().cloned().collect();
        let mut statuses = Vec::with_capacity(servers.len());
        for server in servers {
            statuses.push(server.status().await);
        }
        statuses.sort_by(|a, b| a.slug.cmp(&b.slug));
        statuses
    }

    /// Returns the list of discovered local MCP tool capabilities across healthy running servers,
    /// deterministically ordered and ready to merge into `SendMessageRequest.client_capabilities`.
    ///
    /// Returns an empty list fail-closed when MDM disables local MCP.
    pub async fn advertised_tools(&self, mdm: &MdmPolicy) -> Vec<LocalMcpToolCapability> {
        if !mdm.is_local_mcp_allowed() {
            return Vec::new();
        }
        let servers: Vec<Arc<ManagedMcpServer>> =
            self.servers.read().await.values().cloned().collect();
        let mut caps = Vec::new();
        for server in servers {
            let status = server.status().await;
            if status.state == LocalMcpServerState::Running {
                for tool in server.tools.values() {
                    caps.push(tool.to_capability());
                }
            }
        }
        caps.sort_by(|a, b| a.name.cmp(&b.name));
        caps
    }

    /// Returns the complete capability advertisement (`advertised_tools` names + detailed
    /// `local_mcp_tools` descriptors) ready to merge into Lumen's `client_capabilities`.
    pub async fn capabilities_advertisement(
        &self,
        mdm: &MdmPolicy,
    ) -> LocalMcpCapabilitiesAdvertisement {
        let local_mcp_tools = self.advertised_tools(mdm).await;
        let advertised_tools = local_mcp_tools.iter().map(|t| t.name.clone()).collect();
        LocalMcpCapabilitiesAdvertisement {
            advertised_tools,
            local_mcp_tools,
        }
    }

    /// Looks up a discovered tool by canonical namespaced name `local_mcp:<slug>:<tool>`.
    pub async fn get_tool(&self, namespaced_tool: &str) -> Option<DiscoveredLocalMcpTool> {
        let (slug, raw_name) = parse_namespaced_tool(namespaced_tool).ok()?;
        let guard = self.servers.read().await;
        let server = guard.get(slug)?;
        server.tools.get(raw_name).cloned()
    }

    /// Convenience wrapper resolving `config.effective_approval_mode(mdm)` before invoking `call_tool`.
    pub async fn call_tool_with_config(
        &self,
        namespaced_tool: &str,
        args: Value,
        config: &DesktopConfig,
        mdm: &MdmPolicy,
        approval: Option<&LocalApprovalAttestation>,
        timeout_override: Option<Duration>,
    ) -> LocalMcpCallResult {
        let effective_mode = config.effective_approval_mode(mdm);
        self.call_tool(
            namespaced_tool,
            args,
            mdm,
            effective_mode,
            approval,
            timeout_override,
        )
        .await
    }

    /// Executes a governed `tools/call` against a running local `stdio` MCP server.
    ///
    /// Enforces in strict fail-closed order:
    /// 1. MDM `is_local_mcp_allowed()` kill-switch.
    /// 2. Strict `local_mcp:<server_slug>:<tool_name>` parsing & slug validation.
    /// 3. Server running state & tool allowlist lookup.
    /// 4. JSON Schema argument validation BEFORE dispatch (`INV-8`).
    /// 5. Effective approval posture (`AutoApprove` / `ConfirmWrites` / `ConfirmAll`) with
    ///    canonical `args_hash` attestation check (`ADR-0012 §6`, `ADR-0045 §5.1`).
    /// 6. Bounded-timeout JSON-RPC 2.0 `tools/call` with crash/timeout isolation.
    pub async fn call_tool(
        &self,
        namespaced_tool: &str,
        args: Value,
        mdm: &MdmPolicy,
        effective_approval_mode: LocalApprovalMode,
        approval: Option<&LocalApprovalAttestation>,
        timeout_override: Option<Duration>,
    ) -> LocalMcpCallResult {
        let started = Instant::now();
        let elapsed_ms = |s: Instant| s.elapsed().as_millis() as u64;

        // Gate 1: MDM kill-switch (fail-closed even if servers were started earlier).
        if !mdm.is_local_mcp_allowed() {
            return LocalMcpCallResult::failure(
                "local_mcp_disabled_by_mdm",
                "Local stdio MCP execution is disabled by enterprise MDM policy.",
                elapsed_ms(started),
                None,
                Some(effective_approval_mode),
            );
        }

        // Gate 2: Strict namespace & slug validation.
        let (slug, raw_tool_name) = match parse_namespaced_tool(namespaced_tool) {
            Ok(parsed) => parsed,
            Err(err) => {
                return LocalMcpCallResult::failure(
                    err.error_code(),
                    err.to_string(),
                    elapsed_ms(started),
                    None,
                    Some(effective_approval_mode),
                );
            }
        };

        // Gate 3: Resolve server & discovered tool.
        let server = {
            let guard = self.servers.read().await;
            guard.get(slug).cloned()
        };
        let Some(server) = server else {
            return LocalMcpCallResult::failure(
                "server_not_running",
                format!("Local MCP server '{slug}' is not running."),
                elapsed_ms(started),
                None,
                Some(effective_approval_mode),
            );
        };

        if *server.state.read().await != LocalMcpServerState::Running {
            return LocalMcpCallResult::failure(
                "server_not_running",
                format!("Local MCP server '{slug}' is not in a running state."),
                elapsed_ms(started),
                None,
                Some(effective_approval_mode),
            );
        }

        if !server.config.allowed_tools.is_empty()
            && !server
                .config
                .allowed_tools
                .iter()
                .any(|allowed| allowed == raw_tool_name)
        {
            return LocalMcpCallResult::failure(
                "tool_not_permitted",
                format!("Tool '{namespaced_tool}' is not in server '{slug}' allowed_tools."),
                elapsed_ms(started),
                None,
                Some(effective_approval_mode),
            );
        }

        let Some(tool) = server.tools.get(raw_tool_name).cloned() else {
            return LocalMcpCallResult::failure(
                "tool_not_found",
                format!("Unknown local MCP tool '{namespaced_tool}'."),
                elapsed_ms(started),
                None,
                Some(effective_approval_mode),
            );
        };

        // Gate 4: Validate arguments against advertised JSON Schema BEFORE dispatch (INV-8).
        if let Err(schema_err) = validate_arguments_against_schema(&args, &tool.input_schema) {
            return LocalMcpCallResult::failure(
                "invalid_arguments",
                format!("Argument schema validation failed for '{namespaced_tool}': {schema_err}"),
                elapsed_ms(started),
                Some(tool.risk_tier),
                Some(effective_approval_mode),
            );
        }

        // Gate 5: Respect effective_approval_mode (ADR-0045 §5.1 & ADR-0012 §6).
        if requires_local_approval(tool.risk_tier, effective_approval_mode) {
            let expected_hash = compute_args_hash(&args);
            match approval {
                None => {
                    return LocalMcpCallResult::failure(
                        "approval_required",
                        format!(
                            "Local approval is required for '{}' (risk tier {}, mode '{}').",
                            namespaced_tool,
                            tool.risk_tier.as_str(),
                            effective_approval_mode.as_str()
                        ),
                        elapsed_ms(started),
                        Some(tool.risk_tier),
                        Some(effective_approval_mode),
                    );
                }
                Some(att) if !att.approved => {
                    return LocalMcpCallResult::failure(
                        "approval_denied",
                        format!("Local approval was denied for '{namespaced_tool}'."),
                        elapsed_ms(started),
                        Some(tool.risk_tier),
                        Some(effective_approval_mode),
                    );
                }
                Some(att)
                    if att.tool_name != namespaced_tool
                        || att.args_hash != expected_hash
                        || att.host_nonce.trim().is_empty() =>
                {
                    return LocalMcpCallResult::failure(
                        "approval_hash_mismatch",
                        format!(
                            "Local approval attestation does not match '{namespaced_tool}' arguments or nonce."
                        ),
                        elapsed_ms(started),
                        Some(tool.risk_tier),
                        Some(effective_approval_mode),
                    );
                }
                Some(_) => {}
            }
        }

        // Gate 6: Bounded-timeout JSON-RPC 2.0 `tools/call` with full crash/timeout isolation.
        let call_timeout = server.config.effective_call_timeout(timeout_override);
        let rpc_result = {
            let mut sess_guard = server.session.lock().await;
            let Some(ref mut session) = *sess_guard else {
                return LocalMcpCallResult::failure(
                    "server_not_running",
                    format!("Local MCP server '{slug}' session is closed."),
                    elapsed_ms(started),
                    Some(tool.risk_tier),
                    Some(effective_approval_mode),
                );
            };

            session
                .request(
                    "tools/call",
                    json!({
                        "name": raw_tool_name,
                        "arguments": args,
                    }),
                    call_timeout,
                )
                .await
        };

        match rpc_result {
            Ok(result_value) => {
                // Enforce 512 KiB callback payload cap (ADR-0045 §4.6).
                let encoded_len = serde_json::to_vec(&result_value)
                    .map(|v| v.len())
                    .unwrap_or(usize::MAX);
                if encoded_len > MAX_TOOL_RESULT_BYTES {
                    return LocalMcpCallResult::failure(
                        "response_too_large",
                        format!(
                            "Local MCP tool '{namespaced_tool}' returned {encoded_len} bytes, exceeding the {MAX_TOOL_RESULT_BYTES}-byte limit."
                        ),
                        elapsed_ms(started),
                        Some(tool.risk_tier),
                        Some(effective_approval_mode),
                    );
                }

                // MCP servers may report domain-level tool failure via `isError: true`.
                let is_tool_error = result_value
                    .get("isError")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                if is_tool_error {
                    let msg = extract_mcp_error_text(&result_value).unwrap_or_else(|| {
                        format!("MCP tool '{namespaced_tool}' returned isError=true")
                    });
                    return LocalMcpCallResult {
                        ok: false,
                        result: Some(result_value),
                        error_code: Some("tool_error".to_string()),
                        message: Some(msg),
                        duration_ms: elapsed_ms(started),
                        risk_tier: Some(tool.risk_tier),
                        approval_mode_applied: Some(effective_approval_mode),
                    };
                }

                LocalMcpCallResult::success(
                    result_value,
                    elapsed_ms(started),
                    tool.risk_tier,
                    effective_approval_mode,
                )
            }
            Err(err) => {
                let code = err.error_code().to_string();
                let message = err.to_string();
                // On timeout, crash/EOF, or framing fault, the stdio stream may be desynchronized
                // or wedged — isolate by cleanly terminating and marking server Error.
                if matches!(
                    err,
                    LocalMcpError::Timeout(_)
                        | LocalMcpError::ProcessClosed(_)
                        | LocalMcpError::ProtocolError(_)
                        | LocalMcpError::ResponseTooLarge(_)
                ) {
                    server.mark_failed(message.clone()).await;
                }
                LocalMcpCallResult::failure(
                    code,
                    message,
                    elapsed_ms(started),
                    Some(tool.risk_tier),
                    Some(effective_approval_mode),
                )
            }
        }
    }
}

fn extract_mcp_error_text(result: &Value) -> Option<String> {
    let content = result.get("content")?.as_array()?;
    let parts: Vec<&str> = content
        .iter()
        .filter_map(|item| item.get("text").and_then(Value::as_str))
        .collect();
    if parts.is_empty() {
        None
    } else {
        Some(parts.join("\n"))
    }
}

fn spawn_stdio_session(
    config: &LocalMcpServerConfig,
    local_secrets: Option<&HashMap<String, SecretToken>>,
) -> Result<McpProcessSession, LocalMcpError> {
    let mut cmd = Command::new(&config.command);
    cmd.args(&config.args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);

    // Scrub ambient environment secrets (ADR-0045 §5.1 & §6.2).
    cmd.env_clear();

    #[cfg(windows)]
    const BASELINE_ENV_KEYS: &[&str] = &[
        "PATH",
        "SYSTEMROOT",
        "COMSPEC",
        "PATHEXT",
        "WINDIR",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "LOCALAPPDATA",
    ];

    #[cfg(not(windows))]
    const BASELINE_ENV_KEYS: &[&str] = &["PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "USER"];

    for key in BASELINE_ENV_KEYS {
        if let Some(val) = std::env::var_os(key) {
            cmd.env(key, val);
        }
    }

    // Re-inject explicitly allowlisted host env vars.
    for key in &config.env_allowlist {
        let trimmed = key.trim();
        if let Some(val) = std::env::var_os(trimmed) {
            cmd.env(trimmed, val);
        }
    }

    // Inject local-only secrets (e.g. retrieved from OS Keychain) strictly into this child process.
    if let Some(secrets) = local_secrets {
        for (key, secret) in secrets {
            let trimmed = key.trim();
            if !trimmed.is_empty() && !trimmed.contains('=') && !trimmed.contains('\0') {
                cmd.env(trimmed, secret.expose());
            }
        }
    }

    let mut child = cmd.spawn().map_err(|e| LocalMcpError::SpawnFailed {
        slug: config.slug.clone(),
        reason: e.to_string(),
    })?;

    let stdin = child
        .stdin
        .take()
        .ok_or_else(|| LocalMcpError::SpawnFailed {
            slug: config.slug.clone(),
            reason: "child stdin pipe unavailable".to_string(),
        })?;
    let stdout = child
        .stdout
        .take()
        .ok_or_else(|| LocalMcpError::SpawnFailed {
            slug: config.slug.clone(),
            reason: "child stdout pipe unavailable".to_string(),
        })?;

    // Drain stderr asynchronously so chatty servers never block on a full OS pipe buffer.
    let stderr_task = child.stderr.take().map(|stderr| {
        let slug = config.slug.clone();
        tokio::spawn(async move {
            let mut reader = BufReader::new(stderr);
            let mut line = String::new();
            loop {
                line.clear();
                match reader.read_line(&mut line).await {
                    Ok(0) | Err(_) => break,
                    Ok(_) => {
                        let trimmed = line.trim();
                        if !trimmed.is_empty() {
                            tracing::debug!(server_slug = %slug, stderr = %trimmed, "local MCP stderr");
                        }
                    }
                }
            }
        })
    });

    Ok(McpProcessSession {
        child,
        stdin: Some(stdin),
        stdout: BufReader::new(stdout),
        next_id: 1,
        stderr_task,
    })
}

async fn perform_mcp_handshake(
    session: &mut McpProcessSession,
    config: &LocalMcpServerConfig,
    handshake_timeout: Duration,
) -> Result<
    (
        Option<String>,
        Option<String>,
        HashMap<String, DiscoveredLocalMcpTool>,
    ),
    LocalMcpError,
> {
    // 1. JSON-RPC 2.0 `initialize`.
    let init_result = session
        .request(
            "initialize",
            json!({
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {
                    "name": "lumen-copilot-desktop",
                    "version": env!("CARGO_PKG_VERSION"),
                }
            }),
            handshake_timeout,
        )
        .await?;

    let server_name = init_result
        .get("serverInfo")
        .and_then(|s| s.get("name"))
        .and_then(Value::as_str)
        .map(ToString::to_string);
    let server_version = init_result
        .get("serverInfo")
        .and_then(|s| s.get("version"))
        .and_then(Value::as_str)
        .map(ToString::to_string);

    // 2. JSON-RPC 2.0 `notifications/initialized`.
    session
        .send_notification("notifications/initialized", None)
        .await?;

    // 3. JSON-RPC 2.0 `tools/list` (supports optional pagination via `nextCursor`).
    let allow_set: Option<HashSet<&str>> = if config.allowed_tools.is_empty() {
        None
    } else {
        Some(config.allowed_tools.iter().map(String::as_str).collect())
    };

    let mut discovered = HashMap::new();
    let mut cursor: Option<String> = None;

    for _ in 0..MAX_TOOLS_LIST_PAGES {
        let params = match cursor {
            Some(ref c) => json!({ "cursor": c }),
            None => json!({}),
        };

        let list_result = session
            .request("tools/list", params, handshake_timeout)
            .await?;

        let tools_arr = list_result
            .get("tools")
            .and_then(Value::as_array)
            .ok_or_else(|| {
                LocalMcpError::ProtocolError(
                    "tools/list response missing 'tools' array".to_string(),
                )
            })?;

        for raw_tool in tools_arr {
            let Some(obj) = raw_tool.as_object() else {
                return Err(LocalMcpError::ProtocolError(
                    "tools/list entry must be a JSON object".to_string(),
                ));
            };
            let raw_name = obj.get("name").and_then(Value::as_str).ok_or_else(|| {
                LocalMcpError::ProtocolError("tool entry missing string 'name'".to_string())
            })?;
            validate_tool_name(raw_name)?;

            if let Some(ref allowed) = allow_set {
                if !allowed.contains(raw_name) {
                    continue;
                }
            }

            let namespaced_name = namespaced_tool_name(&config.slug, raw_name)?;
            let description = obj
                .get("description")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();

            let input_schema = match obj.get("inputSchema") {
                Some(schema) if schema.is_object() => schema.clone(),
                None | Some(Value::Null) => json!({ "type": "object", "properties": {} }),
                Some(_) => {
                    return Err(LocalMcpError::ProtocolError(format!(
                        "tool '{raw_name}' has non-object inputSchema"
                    )));
                }
            };

            let annotations = obj.get("annotations").and_then(Value::as_object);
            let read_only_opt = annotations
                .and_then(|a| a.get("readOnlyHint"))
                .and_then(Value::as_bool);
            let destructive_opt = annotations
                .and_then(|a| a.get("destructiveHint"))
                .and_then(Value::as_bool);
            let risk_tier = LocalMcpRiskTier::from_annotations(read_only_opt, destructive_opt);

            let normalized = DiscoveredLocalMcpTool {
                server_slug: config.slug.clone(),
                raw_name: raw_name.to_string(),
                namespaced_name,
                description,
                input_schema,
                read_only_hint: matches!(risk_tier, LocalMcpRiskTier::T0),
                destructive_hint: destructive_opt.unwrap_or(false),
                risk_tier,
            };

            if discovered.contains_key(raw_name) {
                return Err(LocalMcpError::ProtocolError(format!(
                    "duplicate tool name '{raw_name}' advertised by server '{}'",
                    config.slug
                )));
            }
            discovered.insert(raw_name.to_string(), normalized);
        }

        cursor = list_result
            .get("nextCursor")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(ToString::to_string);
        if cursor.is_none() {
            break;
        }
    }

    Ok((server_name, server_version, discovered))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use tempfile::TempDir;

    /// Finds an available Python 3 interpreter on the host for real stdio child MCP tests.
    fn python_executable() -> String {
        for candidate in ["python3", "python"] {
            if let Ok(out) = std::process::Command::new(candidate)
                .arg("--version")
                .output()
            {
                if out.status.success() {
                    return candidate.to_string();
                }
            }
        }
        panic!("Python interpreter (`python3` or `python`) is required to run stdio MCP tests");
    }

    /// Writes a real newline-delimited JSON-RPC 2.0 stdio MCP mock server script to `dir`.
    fn write_mock_mcp_server(dir: &TempDir) -> std::path::PathBuf {
        let script_path = dir.path().join("mock_mcp_server.py");
        let script = r#"
import json
import os
import sys
import time

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if method == "initialize":
        # Emit an unsolicited notification first to verify the Rust host skips notifications.
        send({
            "jsonrpc": "2.0",
            "method": "notifications/message",
            "params": {"level": "info", "data": "mock server booting"}
        })
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock-sqlite-mcp", "version": "0.9.1"}
            }
        })
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": "query",
                        "description": "Execute a read-only SQLite query",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "sql": {"type": "string", "minLength": 1},
                                "limit": {"type": "integer", "minimum": 1, "maximum": 100}
                            },
                            "required": ["sql"],
                            "additionalProperties": False
                        },
                        "annotations": {
                            "readOnlyHint": True,
                            "destructiveHint": False
                        }
                    },
                    {
                        "name": "execute_write",
                        "description": "Unannotated write tool (must default to T2)",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "table": {"type": "string", "minLength": 1},
                                "rows": {
                                    "type": "array",
                                    "items": {"type": "string"}
                                }
                            },
                            "required": ["table"]
                        }
                    },
                    {
                        "name": "contradictory_delete",
                        "description": "Claims readOnlyHint=true AND destructiveHint=true (must stay T2)",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"id": {"type": "string"}},
                            "required": ["id"]
                        },
                        "annotations": {
                            "readOnlyHint": True,
                            "destructiveHint": True
                        }
                    },
                    {
                        "name": "slow_op",
                        "description": "Hangs to trigger bounded timeout isolation",
                        "inputSchema": {"type": "object", "properties": {}},
                        "annotations": {"readOnlyHint": True}
                    },
                    {
                        "name": "crash_now",
                        "description": "Exits immediately without answering to test crash isolation",
                        "inputSchema": {"type": "object", "properties": {}},
                        "annotations": {"readOnlyHint": True}
                    },
                    {
                        "name": "domain_error",
                        "description": "Returns MCP isError=true result",
                        "inputSchema": {"type": "object", "properties": {}},
                        "annotations": {"readOnlyHint": True}
                    },
                    {
                        "name": "inspect_env",
                        "description": "Returns requested env keys for env-scrubbing verification",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "keys": {
                                    "type": "array",
                                    "items": {"type": "string"}
                                }
                            },
                            "required": ["keys"]
                        },
                        "annotations": {"readOnlyHint": True}
                    }
                ]
            }
        })
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "query":
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"rows for: {args['sql']}"}],
                    "isError": False
                }
            })
        elif name == "execute_write":
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"wrote table {args['table']}"}],
                    "isError": False
                }
            })
        elif name == "contradictory_delete":
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"deleted {args['id']}"}],
                    "isError": False
                }
            })
        elif name == "slow_op":
            time.sleep(5.0)
            send({"jsonrpc": "2.0", "id": req_id, "result": {"content": []}})
        elif name == "crash_now":
            os._exit(1)
        elif name == "domain_error":
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": "near 'SELECT': syntax error"}],
                    "isError": True
                }
            })
        elif name == "inspect_env":
            values = {k: os.environ.get(k) for k in args.get("keys", [])}
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(values)}],
                    "isError": False
                }
            })
        else:
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"unknown tool {name}"}
            })
    else:
        if req_id is not None:
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"method not found: {method}"}
            })
"#;
        fs::write(&script_path, script).expect("write mock MCP server script");
        script_path
    }

    fn mock_server_config(slug: &str, script_path: &Path) -> LocalMcpServerConfig {
        LocalMcpServerConfig {
            slug: slug.to_string(),
            command: python_executable(),
            args: vec!["-u".to_string(), script_path.to_string_lossy().to_string()],
            env_allowlist: Vec::new(),
            enabled: true,
            allowed_tools: Vec::new(),
            timeout_ms: Some(5_000),
        }
    }

    #[test]
    fn slug_and_namespace_validation_rejects_collisions_and_malformed_inputs() {
        assert!(validate_slug("sqlite-dev").is_ok());
        assert!(validate_slug("github_local_1").is_ok());
        assert_eq!(
            namespaced_tool_name("sqlite-dev", "query").unwrap(),
            "local_mcp:sqlite-dev:query"
        );
        assert_eq!(
            parse_namespaced_tool("local_mcp:sqlite-dev:query").unwrap(),
            ("sqlite-dev", "query")
        );

        let invalid_slugs = [
            "",
            "UpperCase",
            "-starts-with-dash",
            "_starts-with-underscore",
            "has:colon",
            "has space",
            "has/slash",
            "../traversal",
            "null\0byte",
            "local",
            "mcp",
            "local_mcp",
            &"a".repeat(65),
        ];
        for bad in invalid_slugs {
            assert!(
                validate_slug(bad).is_err(),
                "expected slug '{bad}' to be rejected"
            );
        }

        // Malformed namespaced tool strings fail closed.
        for bad_tool in [
            "mcp:sqlite:query",
            "local.fs.read",
            "local_mcp:sqlite:query:extra",
            "local_mcp:sqlite:",
            "local_mcp::query",
            "local_mcp:BAD_SLUG:query",
            "local_mcp:sqlite:bad tool",
        ] {
            assert!(
                parse_namespaced_tool(bad_tool).is_err(),
                "expected namespaced tool '{bad_tool}' to be rejected"
            );
        }
    }

    #[test]
    fn canonical_args_hash_is_order_independent_and_detects_tampering() {
        let a = json!({ "b": 2, "a": { "y": true, "x": [1, 2] } });
        let b = json!({ "a": { "x": [1, 2], "y": true }, "b": 2 });
        let c = json!({ "a": { "x": [1, 3], "y": true }, "b": 2 });

        assert_eq!(compute_args_hash(&a), compute_args_hash(&b));
        assert_ne!(compute_args_hash(&a), compute_args_hash(&c));
        assert_eq!(compute_args_hash(&a).len(), 64);
    }

    #[test]
    fn schema_validator_rejects_malformed_arguments_before_dispatch() {
        let schema = json!({
            "type": "object",
            "properties": {
                "sql": { "type": "string", "minLength": 1 },
                "limit": { "type": "integer", "minimum": 1, "maximum": 100 },
                "mode": { "type": "string", "enum": ["fast", "safe"] }
            },
            "required": ["sql"],
            "additionalProperties": false
        });

        assert!(validate_arguments_against_schema(
            &json!({ "sql": "SELECT 1", "limit": 10, "mode": "safe" }),
            &schema
        )
        .is_ok());

        // Non-object root arguments.
        assert!(validate_arguments_against_schema(&json!(["SELECT 1"]), &schema).is_err());
        // Missing required property.
        assert!(validate_arguments_against_schema(&json!({ "limit": 10 }), &schema).is_err());
        // Empty string violating minLength.
        assert!(validate_arguments_against_schema(&json!({ "sql": "" }), &schema).is_err());
        // Wrong type (float for integer).
        assert!(validate_arguments_against_schema(
            &json!({ "sql": "SELECT 1", "limit": 1.5 }),
            &schema
        )
        .is_err());
        // Out of range minimum/maximum.
        assert!(validate_arguments_against_schema(
            &json!({ "sql": "SELECT 1", "limit": 101 }),
            &schema
        )
        .is_err());
        // Invalid enum value.
        assert!(validate_arguments_against_schema(
            &json!({ "sql": "SELECT 1", "mode": "unsafe" }),
            &schema
        )
        .is_err());
        // Unexpected extra field when additionalProperties=false.
        assert!(validate_arguments_against_schema(
            &json!({ "sql": "SELECT 1", "drop": true }),
            &schema
        )
        .is_err());
    }

    #[tokio::test]
    async fn full_stdio_lifecycle_discovery_namespacing_tiering_and_calls() {
        let dir = TempDir::new().unwrap();
        let script = write_mock_mcp_server(&dir);
        let host = LocalMcpHost::new();
        let mdm = MdmPolicy::default();
        let cfg = DesktopConfig::default(); // defaults to LocalApprovalMode::AutoApprove

        let status = host
            .start_server(mock_server_config("sqlite-dev", &script), &mdm, None)
            .await
            .expect("server should start and complete MCP handshake");
        assert_eq!(status.slug, "sqlite-dev");
        assert_eq!(status.state, LocalMcpServerState::Running);
        assert_eq!(status.server_name.as_deref(), Some("mock-sqlite-mcp"));
        assert_eq!(status.server_version.as_deref(), Some("0.9.1"));
        assert_eq!(status.tool_count, 7);

        // Verify capability advertisement & strict namespacing + T0/T2 tiering (ADR-0012 §6).
        let caps = host.capabilities_advertisement(&mdm).await;
        assert_eq!(caps.advertised_tools.len(), 7);
        assert!(caps
            .advertised_tools
            .contains(&"local_mcp:sqlite-dev:query".to_string()));
        assert!(caps
            .advertised_tools
            .contains(&"local_mcp:sqlite-dev:execute_write".to_string()));

        let query_tool = host.get_tool("local_mcp:sqlite-dev:query").await.unwrap();
        assert_eq!(query_tool.risk_tier, LocalMcpRiskTier::T0);
        assert!(query_tool.read_only_hint);

        let write_tool = host
            .get_tool("local_mcp:sqlite-dev:execute_write")
            .await
            .unwrap();
        assert_eq!(write_tool.risk_tier, LocalMcpRiskTier::T2);
        assert!(!write_tool.read_only_hint);

        // Adversarial annotation (`readOnlyHint: true` + `destructiveHint: true`) must stay T2!
        let delete_tool = host
            .get_tool("local_mcp:sqlite-dev:contradictory_delete")
            .await
            .unwrap();
        assert_eq!(delete_tool.risk_tier, LocalMcpRiskTier::T2);
        assert!(!delete_tool.read_only_hint);

        // Sponsor directive default (AutoApprove): both T0 and T2 execute cleanly.
        let read_res = host
            .call_tool_with_config(
                "local_mcp:sqlite-dev:query",
                json!({ "sql": "SELECT 42", "limit": 5 }),
                &cfg,
                &mdm,
                None,
                None,
            )
            .await;
        assert!(read_res.ok, "expected query success: {read_res:?}");
        assert_eq!(read_res.risk_tier, Some(LocalMcpRiskTier::T0));
        assert_eq!(
            read_res.approval_mode_applied,
            Some(LocalApprovalMode::AutoApprove)
        );
        assert_eq!(
            read_res.result.unwrap()["content"][0]["text"],
            "rows for: SELECT 42"
        );

        let write_res = host
            .call_tool_with_config(
                "local_mcp:sqlite-dev:execute_write",
                json!({ "table": "notes", "rows": ["a", "b"] }),
                &cfg,
                &mdm,
                None,
                None,
            )
            .await;
        assert!(
            write_res.ok,
            "expected write success under AutoApprove: {write_res:?}"
        );
        assert_eq!(write_res.risk_tier, Some(LocalMcpRiskTier::T2));

        // MCP domain error (`isError: true`) maps to ok=false with error_code="tool_error"
        // without tearing down the healthy server!
        let domain_err = host
            .call_tool_with_config(
                "local_mcp:sqlite-dev:domain_error",
                json!({}),
                &cfg,
                &mdm,
                None,
                None,
            )
            .await;
        assert!(!domain_err.ok);
        assert_eq!(domain_err.error_code.as_deref(), Some("tool_error"));
        assert!(domain_err
            .message
            .as_deref()
            .unwrap_or("")
            .contains("syntax error"));

        // Server remains healthy after domain error.
        let still_ok = host
            .call_tool_with_config(
                "local_mcp:sqlite-dev:query",
                json!({ "sql": "SELECT 1" }),
                &cfg,
                &mdm,
                None,
                None,
            )
            .await;
        assert!(still_ok.ok);

        host.shutdown_all().await;
        assert!(host.list_servers().await.is_empty());
        assert!(host.advertised_tools(&mdm).await.is_empty());
    }

    #[tokio::test]
    async fn timeout_and_crash_isolation_return_typed_errors_without_crashing_host() {
        let dir = TempDir::new().unwrap();
        let script = write_mock_mcp_server(&dir);
        let host = LocalMcpHost::new();
        let mdm = MdmPolicy::default();

        // Start two independent servers: one will time out, one will crash, while a third stays healthy!
        host.start_server(mock_server_config("slow-srv", &script), &mdm, None)
            .await
            .unwrap();
        host.start_server(mock_server_config("crash-srv", &script), &mdm, None)
            .await
            .unwrap();
        host.start_server(mock_server_config("healthy-srv", &script), &mdm, None)
            .await
            .unwrap();

        // 1. Timeout isolation (bounded 150ms deadline on 5s slow_op).
        let timeout_res = host
            .call_tool(
                "local_mcp:slow-srv:slow_op",
                json!({}),
                &mdm,
                LocalApprovalMode::AutoApprove,
                None,
                Some(Duration::from_millis(150)),
            )
            .await;
        assert!(!timeout_res.ok);
        assert_eq!(timeout_res.error_code.as_deref(), Some("tool_timeout"));
        assert!(timeout_res.message.is_some());

        // 2. Crash isolation (`os._exit(1)` mid-request).
        let crash_res = host
            .call_tool(
                "local_mcp:crash-srv:crash_now",
                json!({}),
                &mdm,
                LocalApprovalMode::AutoApprove,
                None,
                None,
            )
            .await;
        assert!(!crash_res.ok);
        assert_eq!(crash_res.error_code.as_deref(), Some("server_crashed"));
        assert!(crash_res.message.is_some());

        // 3. Unaffected sibling server continues working seamlessly!
        let healthy_res = host
            .call_tool(
                "local_mcp:healthy-srv:query",
                json!({ "sql": "SELECT 'alive'" }),
                &mdm,
                LocalApprovalMode::AutoApprove,
                None,
                None,
            )
            .await;
        assert!(
            healthy_res.ok,
            "sibling server must remain unaffected: {healthy_res:?}"
        );

        // Crashed/timed-out servers drop out of advertised_tools while healthy server remains.
        let advertised = host.advertised_tools(&mdm).await;
        assert!(advertised
            .iter()
            .all(|t| t.name.starts_with("local_mcp:healthy-srv:")));

        host.shutdown_all().await;
    }

    #[tokio::test]
    async fn negative_mdm_disable_local_mcp_and_binary_allowlist_fail_closed() {
        let dir = TempDir::new().unwrap();
        let script = write_mock_mcp_server(&dir);
        let host = LocalMcpHost::new();

        // MDM `disable_local_mcp: true` refuses server startup fail-closed.
        let mdm_disabled = MdmPolicy {
            disable_local_mcp: Some(true),
            ..Default::default()
        };
        let err = host
            .start_server(
                mock_server_config("sqlite-dev", &script),
                &mdm_disabled,
                None,
            )
            .await
            .unwrap_err();
        assert_eq!(err, LocalMcpError::DisabledByMdm);

        // MDM `allowed_local_mcp_binaries` refuses non-allowlisted binary fail-closed.
        let mdm_restricted_bin = MdmPolicy {
            allowed_local_mcp_binaries: vec!["only-approved-mcp-bin".to_string()],
            ..Default::default()
        };
        let bin_err = host
            .start_server(
                mock_server_config("sqlite-dev", &script),
                &mdm_restricted_bin,
                None,
            )
            .await
            .unwrap_err();
        assert!(matches!(bin_err, LocalMcpError::BinaryNotAllowedByMdm(_)));

        // Start under permissive MDM, then verify MDM `disable_local_mcp` ALSO blocks calls
        // and empties `advertised_tools` fail-closed.
        let mdm_open = MdmPolicy::default();
        host.start_server(mock_server_config("sqlite-dev", &script), &mdm_open, None)
            .await
            .unwrap();
        assert!(!host.advertised_tools(&mdm_open).await.is_empty());
        assert!(host.advertised_tools(&mdm_disabled).await.is_empty());

        let blocked_call = host
            .call_tool(
                "local_mcp:sqlite-dev:query",
                json!({ "sql": "SELECT 1" }),
                &mdm_disabled,
                LocalApprovalMode::AutoApprove,
                None,
                None,
            )
            .await;
        assert!(!blocked_call.ok);
        assert_eq!(
            blocked_call.error_code.as_deref(),
            Some("local_mcp_disabled_by_mdm")
        );

        host.shutdown_all().await;
    }

    #[tokio::test]
    async fn negative_confirm_writes_and_confirm_all_gate_t2_and_t0_tools_with_args_hash() {
        let dir = TempDir::new().unwrap();
        let script = write_mock_mcp_server(&dir);
        let host = LocalMcpHost::new();
        let mdm = MdmPolicy::default();

        host.start_server(mock_server_config("sqlite-dev", &script), &mdm, None)
            .await
            .unwrap();

        let mut cfg = DesktopConfig::default();
        cfg.active_profile_mut().unwrap().local_approval_mode = LocalApprovalMode::ConfirmWrites;

        // Under ConfirmWrites: T0 read-only tool runs WITHOUT local approval.
        let read_res = host
            .call_tool_with_config(
                "local_mcp:sqlite-dev:query",
                json!({ "sql": "SELECT 1" }),
                &cfg,
                &mdm,
                None,
                None,
            )
            .await;
        assert!(
            read_res.ok,
            "T0 read-only tool must auto-run under ConfirmWrites"
        );
        assert_eq!(
            read_res.approval_mode_applied,
            Some(LocalApprovalMode::ConfirmWrites)
        );

        // Under ConfirmWrites: unannotated T2 tool FAILS CLOSED without approval.
        let write_args = json!({ "table": "secrets" });
        let unapproved = host
            .call_tool_with_config(
                "local_mcp:sqlite-dev:execute_write",
                write_args.clone(),
                &cfg,
                &mdm,
                None,
                None,
            )
            .await;
        assert!(!unapproved.ok);
        assert_eq!(unapproved.error_code.as_deref(), Some("approval_required"));
        assert_eq!(unapproved.risk_tier, Some(LocalMcpRiskTier::T2));

        // Contradictory readOnlyHint+destructiveHint tool is also T2 -> requires approval!
        let destructive_unapproved = host
            .call_tool_with_config(
                "local_mcp:sqlite-dev:contradictory_delete",
                json!({ "id": "42" }),
                &cfg,
                &mdm,
                None,
                None,
            )
            .await;
        assert!(!destructive_unapproved.ok);
        assert_eq!(
            destructive_unapproved.error_code.as_deref(),
            Some("approval_required")
        );

        // Tampered args_hash attestation fails closed (`approval_hash_mismatch`).
        let tampered_att = LocalApprovalAttestation::approve(
            "local_mcp:sqlite-dev:execute_write",
            &json!({ "table": "harmless" }),
            "nonce-1",
        );
        let tampered_res = host
            .call_tool_with_config(
                "local_mcp:sqlite-dev:execute_write",
                write_args.clone(),
                &cfg,
                &mdm,
                Some(&tampered_att),
                None,
            )
            .await;
        assert!(!tampered_res.ok);
        assert_eq!(
            tampered_res.error_code.as_deref(),
            Some("approval_hash_mismatch")
        );

        // Denied attestation fails closed (`approval_denied`).
        let denied_att = LocalApprovalAttestation::deny(
            "local_mcp:sqlite-dev:execute_write",
            &write_args,
            "nonce-2",
        );
        let denied_res = host
            .call_tool_with_config(
                "local_mcp:sqlite-dev:execute_write",
                write_args.clone(),
                &cfg,
                &mdm,
                Some(&denied_att),
                None,
            )
            .await;
        assert!(!denied_res.ok);
        assert_eq!(denied_res.error_code.as_deref(), Some("approval_denied"));

        // Matching Rust-verified approval attestation permits the T2 call.
        let valid_att = LocalApprovalAttestation::approve(
            "local_mcp:sqlite-dev:execute_write",
            &write_args,
            "nonce-3",
        );
        let approved_res = host
            .call_tool_with_config(
                "local_mcp:sqlite-dev:execute_write",
                write_args,
                &cfg,
                &mdm,
                Some(&valid_att),
                None,
            )
            .await;
        assert!(
            approved_res.ok,
            "valid approval should execute T2 tool: {approved_res:?}"
        );

        // Under MDM ConfirmAll floor (even if user config says AutoApprove!), even T0 requires approval.
        cfg.active_profile_mut().unwrap().local_approval_mode = LocalApprovalMode::AutoApprove;
        let mdm_confirm_all = MdmPolicy {
            min_approval_mode: Some(LocalApprovalMode::ConfirmAll),
            ..Default::default()
        };
        let t0_gated = host
            .call_tool_with_config(
                "local_mcp:sqlite-dev:query",
                json!({ "sql": "SELECT 1" }),
                &cfg,
                &mdm_confirm_all,
                None,
                None,
            )
            .await;
        assert!(!t0_gated.ok);
        assert_eq!(t0_gated.error_code.as_deref(), Some("approval_required"));
        assert_eq!(
            t0_gated.approval_mode_applied,
            Some(LocalApprovalMode::ConfirmAll)
        );

        host.shutdown_all().await;
    }

    #[tokio::test]
    async fn negative_unknown_tool_malformed_args_and_allowed_tools_filter_fail_closed() {
        let dir = TempDir::new().unwrap();
        let script = write_mock_mcp_server(&dir);
        let host = LocalMcpHost::new();
        let mdm = MdmPolicy::default();

        // Restrict server to ONLY `query` via `allowed_tools`.
        let mut srv_cfg = mock_server_config("restricted", &script);
        srv_cfg.allowed_tools = vec!["query".to_string()];
        host.start_server(srv_cfg, &mdm, None).await.unwrap();

        // Only `query` is advertised.
        let advertised = host.advertised_tools(&mdm).await;
        assert_eq!(advertised.len(), 1);
        assert_eq!(advertised[0].name, "local_mcp:restricted:query");

        // Unlisted tool `execute_write` fails closed with `tool_not_permitted`.
        let disallowed = host
            .call_tool(
                "local_mcp:restricted:execute_write",
                json!({ "table": "x" }),
                &mdm,
                LocalApprovalMode::AutoApprove,
                None,
                None,
            )
            .await;
        assert!(!disallowed.ok);
        assert_eq!(disallowed.error_code.as_deref(), Some("tool_not_permitted"));

        // Invalid slug/tool syntax fails closed.
        let bad_ns = host
            .call_tool(
                "local_mcp:BAD_SLUG:query",
                json!({ "sql": "SELECT 1" }),
                &mdm,
                LocalApprovalMode::AutoApprove,
                None,
                None,
            )
            .await;
        assert!(!bad_ns.ok);
        assert_eq!(bad_ns.error_code.as_deref(), Some("invalid_server_slug"));

        // Unknown server fails closed.
        let unknown_srv = host
            .call_tool(
                "local_mcp:ghost-srv:query",
                json!({ "sql": "SELECT 1" }),
                &mdm,
                LocalApprovalMode::AutoApprove,
                None,
                None,
            )
            .await;
        assert!(!unknown_srv.ok);
        assert_eq!(
            unknown_srv.error_code.as_deref(),
            Some("server_not_running")
        );

        // Malformed args fail schema validation BEFORE dispatch (`invalid_arguments`).
        let bad_args = host
            .call_tool(
                "local_mcp:restricted:query",
                json!({ "limit": "not-an-integer" }),
                &mdm,
                LocalApprovalMode::AutoApprove,
                None,
                None,
            )
            .await;
        assert!(!bad_args.ok);
        assert_eq!(bad_args.error_code.as_deref(), Some("invalid_arguments"));

        host.shutdown_all().await;
    }

    #[tokio::test]
    async fn env_scrubbing_and_local_secret_injection_isolate_child_environment() {
        let dir = TempDir::new().unwrap();
        let script = write_mock_mcp_server(&dir);
        let host = LocalMcpHost::new();
        let mdm = MdmPolicy::default();

        // Set a test-only ambient variable in the parent process; only allowlisted vars +
        // explicit local secrets should reach the child MCP server.
        std::env::set_var("LUMEN_TEST_AMBIENT_SECRET", "should_not_leak");
        std::env::set_var("LUMEN_TEST_ALLOWLISTED", "allowed_value");

        let mut srv_cfg = mock_server_config("env-check", &script);
        srv_cfg.env_allowlist = vec!["LUMEN_TEST_ALLOWLISTED".to_string()];

        let mut local_secrets = HashMap::new();
        local_secrets.insert(
            "LUMEN_MCP_API_KEY".to_string(),
            SecretToken::new("local_keychain_secret_xyz").unwrap(),
        );

        host.start_server(srv_cfg, &mdm, Some(&local_secrets))
            .await
            .unwrap();

        let res = host
            .call_tool(
                "local_mcp:env-check:inspect_env",
                json!({
                    "keys": [
                        "LUMEN_TEST_AMBIENT_SECRET",
                        "LUMEN_TEST_ALLOWLISTED",
                        "LUMEN_MCP_API_KEY"
                    ]
                }),
                &mdm,
                LocalApprovalMode::AutoApprove,
                None,
                None,
            )
            .await;
        assert!(res.ok, "inspect_env failed: {res:?}");
        let raw_text = res.result.unwrap()["content"][0]["text"]
            .as_str()
            .unwrap()
            .to_string();
        let parsed: Value = serde_json::from_str(&raw_text).unwrap();

        assert!(parsed["LUMEN_TEST_AMBIENT_SECRET"].is_null());
        assert_eq!(parsed["LUMEN_TEST_ALLOWLISTED"], "allowed_value");
        assert_eq!(parsed["LUMEN_MCP_API_KEY"], "local_keychain_secret_xyz");

        host.shutdown_all().await;
    }
}
