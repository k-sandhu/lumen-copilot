//! Persisted desktop configuration, server profiles, configurable execution/approval
//! posture, and enterprise MDM policy seam (ADR-0045 §3.1, §5, §9).
//!
//! Per the ADR-0045 sponsor directive, both local posture knobs default to their most
//! permissive settings (`auto_approve` + `workspace_scoped`) while supporting monotonic
//! tightening (`confirm_writes` / `confirm_all`, `os_sandboxed` / `container`) via user
//! settings, session overrides, tenant admin policy, and immutable enterprise MDM floors.

use std::fs;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use thiserror::Error;
use url::{Host, Url};
use uuid::Uuid;

use crate::local_mcp::LocalMcpServerConfig;
pub use crate::mdm::{LoadedMdmPolicy, MdmPolicySource, MinVersionStatus, SystemMdmPolicyLoader};

/// Default global shortcut for Quick Ask / show-hide toggle.
pub const DEFAULT_GLOBAL_SHORTCUT: &str = "CmdOrCtrl+Shift+Space";

/// Default local-dev server URL used only when creating a fresh unconfigured profile.
pub const DEFAULT_LOCAL_DEV_SERVER_URL: &str = "http://localhost:47181";

/// macOS enterprise MDM managed preferences path (ADR-0045 §9).
pub const MACOS_MDM_PLIST_PATH: &str = "/Library/Managed Preferences/ai.lumencopilot.desktop.plist";

/// Windows enterprise MDM primary registry key (Issue #1123 AC-3).
pub const WINDOWS_MDM_REGISTRY_KEY: &str = r"HKLM\Software\Policies\LumenCopilot";

/// Windows enterprise MDM legacy/subkey path supported for ADR-0045 §9 compatibility.
pub const WINDOWS_MDM_REGISTRY_LEGACY_KEY: &str = r"HKLM\SOFTWARE\Policies\LumenCopilot\Desktop";

#[derive(Debug, Error, PartialEq, Eq)]
pub enum ConfigError {
    #[error("invalid server URL: {0}")]
    InvalidServerUrl(String),
    #[error("insecure HTTP server URL is only permitted for localhost/127.0.0.1 when local-dev mode is enabled and MDM does not lock ServerUrl")]
    InsecureServerUrlDenied,
    #[error("server URL is locked by enterprise MDM policy")]
    ServerUrlLockedByMdm,
    #[error("server profile not found: {0}")]
    ProfileNotFound(String),
    #[error("invalid posture mode: {0}")]
    InvalidPostureMode(String),
    #[error("invalid enterprise MDM policy: {0}")]
    InvalidMdmPolicy(String),
    #[error("invalid semantic version '{0}'")]
    InvalidVersion(String),
    #[error("installed desktop version {current} is below enterprise MDM minimum required version {required}")]
    BelowMinimumVersion { current: String, required: String },
    #[error("configuration I/O error: {0}")]
    Io(String),
    #[error("configuration serialization error: {0}")]
    Serialization(String),
}

/// Auto-update release channel governed by user preference or pinned by enterprise MDM.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum UpdateChannel {
    #[default]
    Stable,
    Beta,
    Enterprise,
}

impl UpdateChannel {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Stable => "stable",
            Self::Beta => "beta",
            Self::Enterprise => "enterprise",
        }
    }
}

/// Parameter A: governs whether local tool invocations execute immediately or pause
/// for Rust-attested native user confirmation (ADR-0045 §5.1).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum LocalApprovalMode {
    /// Strictness rank 0 (default per sponsor directive): execute allowed local tools
    /// immediately while preserving workspace containment, denylists, args_hash, and audit.
    #[default]
    AutoApprove,
    /// Strictness rank 1: read-only local tools auto-run; mutating/exec tools require
    /// Rust-attested native confirmation.
    ConfirmWrites,
    /// Strictness rank 2 (strictest): every local tool invocation requires native confirmation.
    ConfirmAll,
}

impl LocalApprovalMode {
    #[inline]
    pub const fn strictness_rank(self) -> u8 {
        match self {
            Self::AutoApprove => 0,
            Self::ConfirmWrites => 1,
            Self::ConfirmAll => 2,
        }
    }

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::AutoApprove => "auto_approve",
            Self::ConfirmWrites => "confirm_writes",
            Self::ConfirmAll => "confirm_all",
        }
    }

    /// Monotonically returns the stricter of two approval modes.
    #[inline]
    pub const fn stricter(self, other: Self) -> Self {
        if other.strictness_rank() > self.strictness_rank() {
            other
        } else {
            self
        }
    }

    /// Computes `max_strictness(user, session, tenant_floor, mdm_floor)` per ADR-0045 §5.2.
    pub fn effective(
        user_setting: Self,
        session_override: Option<Self>,
        tenant_admin_floor: Option<Self>,
        mdm_policy_floor: Option<Self>,
    ) -> Self {
        let mut mode = user_setting;
        if let Some(s) = session_override {
            mode = mode.stricter(s);
        }
        if let Some(t) = tenant_admin_floor {
            mode = mode.stricter(t);
        }
        if let Some(m) = mdm_policy_floor {
            mode = mode.stricter(m);
        }
        mode
    }
}

/// Parameter B: governs OS-level execution containment enforced by the Rust host
/// (ADR-0045 §5.1).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum LocalSandboxMode {
    /// Strictness rank 0 (default per sponsor directive): canonical workspace containment,
    /// mandatory sensitive-path denylist, scrubbed env, bounded output, and process-tree kill.
    #[default]
    WorkspaceScoped,
    /// Strictness rank 1: OS kernel MAC (macOS Seatbelt / Windows Job Object + AppContainer).
    OsSandboxed,
    /// Strictness rank 2 (strictest): local OCI container runtime isolation.
    Container,
}

impl LocalSandboxMode {
    #[inline]
    pub const fn strictness_rank(self) -> u8 {
        match self {
            Self::WorkspaceScoped => 0,
            Self::OsSandboxed => 1,
            Self::Container => 2,
        }
    }

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::WorkspaceScoped => "workspace_scoped",
            Self::OsSandboxed => "os_sandboxed",
            Self::Container => "container",
        }
    }

    /// Monotonically returns the stricter of two sandbox modes.
    #[inline]
    pub const fn stricter(self, other: Self) -> Self {
        if other.strictness_rank() > self.strictness_rank() {
            other
        } else {
            self
        }
    }

    /// Computes `max_strictness(user, session, tenant_floor, mdm_floor)` per ADR-0045 §5.2.
    pub fn effective(
        user_setting: Self,
        session_override: Option<Self>,
        tenant_admin_floor: Option<Self>,
        mdm_policy_floor: Option<Self>,
    ) -> Self {
        let mut mode = user_setting;
        if let Some(s) = session_override {
            mode = mode.stricter(s);
        }
        if let Some(t) = tenant_admin_floor {
            mode = mode.stricter(t);
        }
        if let Some(m) = mdm_policy_floor {
            mode = mode.stricter(m);
        }
        mode
    }
}

/// A local directory explicitly mounted by the user for desktop tool execution.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct MountedWorkspace {
    pub id: String,
    pub label: String,
    pub root_path: PathBuf,
    #[serde(default)]
    pub read_only: bool,
    /// Explicit per-workspace opt-in for inspecting `.env` files (default `false`, ADR-0045 §6.1).
    #[serde(default)]
    pub allow_dotenv: bool,
}

impl MountedWorkspace {
    /// Converts this workspace to its privacy-safe wire representation containing ONLY
    /// opaque `id`, display `label`, and `read_only` (never raw workstation paths; ADR-0045 §4.3).
    pub fn to_wire_advertisement(&self) -> WorkspaceAdvertisement {
        WorkspaceAdvertisement {
            id: self.id.clone(),
            label: self.label.clone(),
            read_only: self.read_only,
        }
    }
}

/// Privacy-safe workspace descriptor sent in `SendMessageRequest.client_capabilities`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct WorkspaceAdvertisement {
    pub id: String,
    pub label: String,
    pub read_only: bool,
}

/// Persisted remote Lumen backend connection profile.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ServerProfile {
    pub id: String,
    pub name: String,
    pub server_url: String,
    #[serde(default)]
    pub allow_insecure_local_dev: bool,
    pub device_id: String,
    #[serde(default)]
    pub mounted_workspaces: Vec<MountedWorkspace>,
    #[serde(default)]
    pub local_mcp_servers: Vec<LocalMcpServerConfig>,
    #[serde(default)]
    pub local_approval_mode: LocalApprovalMode,
    #[serde(default)]
    pub local_sandbox_mode: LocalSandboxMode,
}

impl ServerProfile {
    /// Creates a new validated `ServerProfile` with sponsor-default lax posture
    /// (`auto_approve` + `workspace_scoped`) and a freshly generated `device_id`.
    pub fn new(
        name: impl Into<String>,
        server_url: &str,
        allow_insecure_local_dev: bool,
    ) -> Result<Self, ConfigError> {
        let normalized_url = validate_server_url(server_url, allow_insecure_local_dev, false)?;
        Ok(Self {
            id: format!("srv_{}", Uuid::new_v4().simple()),
            name: name.into(),
            server_url: normalized_url,
            allow_insecure_local_dev,
            device_id: Uuid::new_v4().to_string(),
            mounted_workspaces: Vec::new(),
            local_mcp_servers: Vec::new(),
            local_approval_mode: LocalApprovalMode::default(),
            local_sandbox_mode: LocalSandboxMode::default(),
        })
    }

    /// Default local development profile used on first launch when no MDM URL is configured.
    pub fn default_local_dev() -> Self {
        Self {
            id: "default".to_string(),
            name: "Local Lumen Dev".to_string(),
            server_url: DEFAULT_LOCAL_DEV_SERVER_URL.to_string(),
            allow_insecure_local_dev: true,
            device_id: Uuid::new_v4().to_string(),
            mounted_workspaces: Vec::new(),
            local_mcp_servers: Vec::new(),
            local_approval_mode: LocalApprovalMode::AutoApprove,
            local_sandbox_mode: LocalSandboxMode::WorkspaceScoped,
        }
    }
}

/// Native shell UX toggles (tray icon + global quick-ask shortcut).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ShellPreferences {
    #[serde(default = "default_true")]
    pub tray_enabled: bool,
    #[serde(default = "default_true")]
    pub global_shortcut_enabled: bool,
    #[serde(default = "default_global_shortcut")]
    pub global_shortcut: String,
}

const fn default_true() -> bool {
    true
}

fn default_global_shortcut() -> String {
    DEFAULT_GLOBAL_SHORTCUT.to_string()
}

impl Default for ShellPreferences {
    fn default() -> Self {
        Self {
            tray_enabled: true,
            global_shortcut_enabled: true,
            global_shortcut: DEFAULT_GLOBAL_SHORTCUT.to_string(),
        }
    }
}

/// Root persisted desktop configuration stored in the user's OS app-config directory.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DesktopConfig {
    pub active_profile_id: String,
    pub profiles: Vec<ServerProfile>,
    #[serde(default)]
    pub shell: ShellPreferences,
}

impl Default for DesktopConfig {
    fn default() -> Self {
        let default_profile = ServerProfile::default_local_dev();
        Self {
            active_profile_id: default_profile.id.clone(),
            profiles: vec![default_profile],
            shell: ShellPreferences::default(),
        }
    }
}

impl DesktopConfig {
    pub fn active_profile(&self) -> Option<&ServerProfile> {
        self.profiles
            .iter()
            .find(|p| p.id == self.active_profile_id)
            .or_else(|| self.profiles.first())
    }

    pub fn active_profile_mut(&mut self) -> Option<&mut ServerProfile> {
        let active_id = self.active_profile_id.clone();
        if let Some(idx) = self.profiles.iter().position(|p| p.id == active_id) {
            self.profiles.get_mut(idx)
        } else {
            self.profiles.first_mut()
        }
    }

    /// Resolves the active profile's effective local approval mode clamped monotonically
    /// against MDM policy floor (ADR-0045 §5.2). Defaults to `LocalApprovalMode::AutoApprove`.
    pub fn effective_approval_mode(&self, mdm: &MdmPolicy) -> LocalApprovalMode {
        self.effective_approval_mode_with_floors(mdm, None, None)
    }

    /// Resolves the active profile's effective local approval mode clamped monotonically
    /// against optional session, tenant admin, and enterprise MDM floors (ADR-0045 §5.2).
    pub fn effective_approval_mode_with_floors(
        &self,
        mdm: &MdmPolicy,
        session_override: Option<LocalApprovalMode>,
        tenant_admin_floor: Option<LocalApprovalMode>,
    ) -> LocalApprovalMode {
        let user_setting = self
            .active_profile()
            .map(|p| p.local_approval_mode)
            .unwrap_or_default();
        LocalApprovalMode::effective(
            user_setting,
            session_override,
            tenant_admin_floor,
            mdm.min_approval_mode,
        )
    }

    /// Resolves the effective local sandbox mode for the active profile clamped against MDM
    /// (defaults to `LocalSandboxMode::WorkspaceScoped` per ADR-0045 sponsor directive).
    pub fn effective_sandbox_mode(&self, mdm: &MdmPolicy) -> LocalSandboxMode {
        let user_mode = self
            .active_profile()
            .map(|p| p.local_sandbox_mode)
            .unwrap_or_default();
        LocalSandboxMode::effective(user_mode, None, None, mdm.min_sandbox_mode)
    }

    pub fn upsert_profile(
        &mut self,
        mut profile: ServerProfile,
        mdm: &MdmPolicy,
    ) -> Result<ServerProfile, ConfigError> {
        if mdm.server_url.is_some() {
            return Err(ConfigError::ServerUrlLockedByMdm);
        }
        profile.server_url =
            validate_server_url(&profile.server_url, profile.allow_insecure_local_dev, false)?;
        if let Some(existing) = self.profiles.iter_mut().find(|p| p.id == profile.id) {
            *existing = profile.clone();
        } else {
            self.profiles.push(profile.clone());
        }
        Ok(profile)
    }

    pub fn switch_active_profile(
        &mut self,
        profile_id: &str,
        mdm: &MdmPolicy,
    ) -> Result<&ServerProfile, ConfigError> {
        if mdm.server_url.is_some() {
            return Err(ConfigError::ServerUrlLockedByMdm);
        }
        if !self.profiles.iter().any(|p| p.id == profile_id) {
            return Err(ConfigError::ProfileNotFound(profile_id.to_string()));
        }
        self.active_profile_id = profile_id.to_string();
        self.active_profile()
            .ok_or_else(|| ConfigError::ProfileNotFound(profile_id.to_string()))
    }

    /// Loads config from `path`, returning `DesktopConfig::default()` if the file does not exist.
    pub fn load_or_default(path: &Path) -> Result<Self, ConfigError> {
        if !path.exists() {
            return Ok(Self::default());
        }
        let raw = fs::read_to_string(path).map_err(|e| ConfigError::Io(e.to_string()))?;
        serde_json::from_str(&raw).map_err(|e| ConfigError::Serialization(e.to_string()))
    }

    /// Atomically persists configuration (write temp sibling file + rename).
    pub fn save_atomic(&self, path: &Path) -> Result<(), ConfigError> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent).map_err(|e| ConfigError::Io(e.to_string()))?;
        }
        let payload = serde_json::to_string_pretty(self)
            .map_err(|e| ConfigError::Serialization(e.to_string()))?;
        let tmp_path = path.with_extension(format!("json.tmp.{}", Uuid::new_v4().simple()));
        fs::write(&tmp_path, payload).map_err(|e| ConfigError::Io(e.to_string()))?;
        if let Err(err) = fs::rename(&tmp_path, path) {
            // On Windows, `fs::rename` fails if destination exists; fall back to copy + remove.
            let _ = fs::remove_file(path);
            fs::rename(&tmp_path, path).map_err(|_| ConfigError::Io(err.to_string()))?;
        }
        Ok(())
    }
}

/// Enterprise MDM policy read by the Rust host (ADR-0045 §9).
///
/// Any populated floor clamps user/session settings monotonically upward and cannot
/// be relaxed by the WebView or local user configuration file.
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "PascalCase", deny_unknown_fields)]
pub struct MdmPolicy {
    #[serde(default)]
    pub server_url: Option<String>,
    #[serde(default)]
    pub allow_local_execution: Option<bool>,
    #[serde(default)]
    pub disable_local_exec: Option<bool>,
    #[serde(default)]
    pub min_approval_mode: Option<LocalApprovalMode>,
    #[serde(default)]
    pub min_sandbox_mode: Option<LocalSandboxMode>,
    #[serde(default)]
    pub allowed_workspace_prefixes: Vec<PathBuf>,
    #[serde(default)]
    pub denied_path_globs: Vec<String>,
    #[serde(default)]
    pub allow_local_mcp: Option<bool>,
    #[serde(default)]
    pub disable_local_mcp: Option<bool>,
    #[serde(default)]
    pub allowed_local_mcp_binaries: Vec<String>,
    #[serde(default)]
    pub disable_auto_update: Option<bool>,
    /// Optional enterprise-pinned update channel (`stable` | `beta` | `enterprise`).
    #[serde(default)]
    pub auto_update_channel: Option<UpdateChannel>,
    /// Optional corporate HTTPS mirror for desktop update manifests.
    #[serde(default)]
    pub update_endpoint_url: Option<String>,
    /// Optional minimum required SemVer desktop application version (Issue #1123 AC-3).
    #[serde(default)]
    pub min_app_version: Option<String>,
}

/// Resolved runtime posture after applying monotonic clamping against MDM and tenant floors.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct EffectivePosture {
    pub local_execution_allowed: bool,
    pub local_mcp_allowed: bool,
    pub effective_approval_mode: LocalApprovalMode,
    pub effective_sandbox_mode: LocalSandboxMode,
    pub server_url_locked: bool,
    pub auto_update_disabled: bool,
}

impl MdmPolicy {
    /// Parses an MDM policy JSON payload (strict `deny_unknown_fields` fails closed on typos)
    /// and validates all security-sensitive fields (`ServerUrl`, `MinAppVersion`, `UpdateEndpointUrl`).
    pub fn from_json_str(raw: &str) -> Result<Self, ConfigError> {
        crate::mdm::parse_mdm_policy_json(raw)
    }

    /// Returns `true` if any enterprise MDM policy restriction or override is configured.
    pub fn is_active(&self) -> bool {
        self.server_url.is_some()
            || self.allow_local_execution.is_some()
            || self.disable_local_exec.is_some()
            || self.min_approval_mode.is_some()
            || self.min_sandbox_mode.is_some()
            || !self.allowed_workspace_prefixes.is_empty()
            || !self.denied_path_globs.is_empty()
            || self.allow_local_mcp.is_some()
            || self.disable_local_mcp.is_some()
            || !self.allowed_local_mcp_binaries.is_empty()
            || self.disable_auto_update.is_some()
            || self.auto_update_channel.is_some()
            || self.update_endpoint_url.is_some()
            || self.min_app_version.is_some()
    }

    /// Validates all constrained fields in this MDM policy fail-closed.
    pub fn validate(&self) -> Result<(), ConfigError> {
        crate::mdm::validate_mdm_policy(self)
    }

    /// Evaluates whether `current_version` satisfies `min_app_version` (if configured).
    pub fn check_min_app_version(
        &self,
        current_version: &str,
    ) -> Result<MinVersionStatus, ConfigError> {
        crate::mdm::evaluate_min_app_version(self, current_version)
    }

    /// Fail-closed check for whether local stdio MCP servers are permitted under MDM policy.
    /// Returns `false` if `allow_local_execution == Some(false)`, `allow_local_mcp == Some(false)`,
    /// or `disable_local_mcp == Some(true)`.
    pub fn is_local_mcp_allowed(&self) -> bool {
        self.allow_local_execution.unwrap_or(true)
            && self.allow_local_mcp.unwrap_or(true)
            && !self.disable_local_mcp.unwrap_or(false)
    }

    /// Returns `true` when enterprise MDM disables local command execution (fail-closed).
    pub fn is_local_exec_disabled(&self) -> bool {
        self.disable_local_exec.unwrap_or(false) || !self.allow_local_execution.unwrap_or(true)
    }

    /// Computes effective posture using monotonic `max_strictness` clamping (ADR-0045 §5.2).
    pub fn resolve_effective_posture(
        &self,
        profile: &ServerProfile,
        session_approval: Option<LocalApprovalMode>,
        session_sandbox: Option<LocalSandboxMode>,
        tenant_approval_floor: Option<LocalApprovalMode>,
        tenant_sandbox_floor: Option<LocalSandboxMode>,
    ) -> EffectivePosture {
        EffectivePosture {
            local_execution_allowed: !self.is_local_exec_disabled(),
            local_mcp_allowed: self.is_local_mcp_allowed(),
            effective_approval_mode: LocalApprovalMode::effective(
                profile.local_approval_mode,
                session_approval,
                tenant_approval_floor,
                self.min_approval_mode,
            ),
            effective_sandbox_mode: LocalSandboxMode::effective(
                profile.local_sandbox_mode,
                session_sandbox,
                tenant_sandbox_floor,
                self.min_sandbox_mode,
            ),
            server_url_locked: self.server_url.is_some(),
            auto_update_disabled: self.disable_auto_update.unwrap_or(false),
        }
    }

    /// Resolves the authoritative server origin for transport calls (MDM lock wins).
    pub fn effective_server_url(&self, profile: &ServerProfile) -> Result<String, ConfigError> {
        if let Some(ref locked) = self.server_url {
            validate_server_url(locked, false, true)
        } else {
            validate_server_url(&profile.server_url, profile.allow_insecure_local_dev, false)
        }
    }
}

/// Seam for loading enterprise MDM overrides (macOS plist / Windows Registry / test fixture).
pub trait MdmPolicyLoader: Send + Sync {
    fn load(&self) -> Result<MdmPolicy, ConfigError>;

    /// Loads the MDM policy together with provenance metadata (`source` and `active` flag).
    fn load_with_source(&self) -> Result<LoadedMdmPolicy, ConfigError> {
        let policy = self.load()?;
        let active = policy.is_active();
        let source = if active {
            MdmPolicySource::CustomLoader
        } else {
            MdmPolicySource::None
        };
        Ok(LoadedMdmPolicy {
            policy,
            source,
            active,
        })
    }
}

/// Resolves the default OS-specific configuration file path for Lumen Copilot Desktop.
pub fn default_config_path() -> PathBuf {
    if let Some(proj) = directories::ProjectDirs::from("ai", "lumencopilot", "desktop") {
        proj.config_dir().join("config.json")
    } else {
        PathBuf::from(".lumen-copilot").join("config.json")
    }
}

/// Validates and normalizes a remote Lumen backend origin per ADR-0045 §3.1:
/// - `https://` origins are accepted by default.
/// - `http://localhost`, `http://127.0.0.1`, and `http://[::1]` are permitted ONLY when
///   `allow_insecure_local_dev == true` and `mdm_locked == false`.
/// - Credentials (`user:pass@`), query strings, fragments, and non-root paths are rejected.
pub fn validate_server_url(
    raw: &str,
    allow_insecure_local_dev: bool,
    mdm_locked: bool,
) -> Result<String, ConfigError> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(ConfigError::InvalidServerUrl(
            "server URL must not be empty".to_string(),
        ));
    }

    let parsed = Url::parse(trimmed).map_err(|e| ConfigError::InvalidServerUrl(e.to_string()))?;

    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(ConfigError::InvalidServerUrl(
            "embedded credentials are not allowed in server URL".to_string(),
        ));
    }
    if parsed.query().is_some() || parsed.fragment().is_some() {
        return Err(ConfigError::InvalidServerUrl(
            "server URL must be an origin without query or fragment".to_string(),
        ));
    }
    if parsed.path() != "" && parsed.path() != "/" {
        return Err(ConfigError::InvalidServerUrl(
            "server URL must be an origin without a path component".to_string(),
        ));
    }

    let host = parsed
        .host()
        .ok_or_else(|| ConfigError::InvalidServerUrl("missing host".to_string()))?;

    match parsed.scheme() {
        "https" => {}
        "http" => {
            if mdm_locked || !allow_insecure_local_dev || !is_loopback_host(&host) {
                return Err(ConfigError::InsecureServerUrlDenied);
            }
        }
        other => {
            return Err(ConfigError::InvalidServerUrl(format!(
                "unsupported scheme '{other}'; expected https"
            )));
        }
    }

    let normalized_host = match host {
        Host::Domain(d) => d.to_ascii_lowercase(),
        Host::Ipv4(ip) => ip.to_string(),
        Host::Ipv6(ip) => format!("[{ip}]"),
    };

    let mut origin = format!("{}://{}", parsed.scheme(), normalized_host);
    if let Some(port) = parsed.port() {
        origin.push_str(&format!(":{port}"));
    }
    Ok(origin)
}

fn is_loopback_host(host: &Host<&str>) -> bool {
    match host {
        Host::Domain(d) => d.eq_ignore_ascii_case("localhost"),
        Host::Ipv4(ip) => ip.is_loopback(),
        Host::Ipv6(ip) => ip.is_loopback(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    #[test]
    fn defaults_match_sponsor_lax_posture_directive() {
        let cfg = DesktopConfig::default();
        let active = cfg.active_profile().expect("default active profile");
        assert_eq!(active.local_approval_mode, LocalApprovalMode::AutoApprove);
        assert_eq!(active.local_sandbox_mode, LocalSandboxMode::WorkspaceScoped);
        assert!(cfg.shell.tray_enabled);
        assert!(cfg.shell.global_shortcut_enabled);
        assert_eq!(cfg.shell.global_shortcut, DEFAULT_GLOBAL_SHORTCUT);

        let profile = ServerProfile::new("Prod", "https://lumen.example.com/", false)
            .expect("valid https profile");
        assert_eq!(profile.server_url, "https://lumen.example.com");
        assert_eq!(profile.local_approval_mode, LocalApprovalMode::AutoApprove);
        assert_eq!(
            profile.local_sandbox_mode,
            LocalSandboxMode::WorkspaceScoped
        );
        assert!(!profile.device_id.is_empty());
    }

    #[test]
    fn strict_posture_toggling_and_monotonic_clamping() {
        let mut profile = ServerProfile::new("Corp", "https://lumen.corp.example", false).unwrap();

        // User can toggle from default lax to strict modes at runtime.
        profile.local_approval_mode = LocalApprovalMode::ConfirmWrites;
        profile.local_sandbox_mode = LocalSandboxMode::OsSandboxed;
        let empty_mdm = MdmPolicy::default();
        let posture = empty_mdm.resolve_effective_posture(&profile, None, None, None, None);
        assert_eq!(
            posture.effective_approval_mode,
            LocalApprovalMode::ConfirmWrites
        );
        assert_eq!(
            posture.effective_sandbox_mode,
            LocalSandboxMode::OsSandboxed
        );

        // N-12: Policy floor downgrade attempt — user requests AutoApprove + WorkspaceScoped
        // while MDM or tenant pins ConfirmWrites / ConfirmAll + OsSandboxed / Container.
        profile.local_approval_mode = LocalApprovalMode::AutoApprove;
        profile.local_sandbox_mode = LocalSandboxMode::WorkspaceScoped;
        let strict_mdm = MdmPolicy {
            min_approval_mode: Some(LocalApprovalMode::ConfirmWrites),
            min_sandbox_mode: Some(LocalSandboxMode::OsSandboxed),
            allow_local_execution: Some(true),
            ..Default::default()
        };
        let clamped = strict_mdm.resolve_effective_posture(
            &profile,
            Some(LocalApprovalMode::AutoApprove),
            Some(LocalSandboxMode::WorkspaceScoped),
            Some(LocalApprovalMode::ConfirmAll),
            Some(LocalSandboxMode::Container),
        );
        assert_eq!(
            clamped.effective_approval_mode,
            LocalApprovalMode::ConfirmAll
        );
        assert_eq!(clamped.effective_sandbox_mode, LocalSandboxMode::Container);
    }

    #[test]
    fn unknown_posture_mode_fails_closed() {
        let bad_approval: Result<LocalApprovalMode, _> = serde_json::from_str("\"yolo\"");
        assert!(bad_approval.is_err());

        let bad_sandbox: Result<LocalSandboxMode, _> = serde_json::from_str("\"none\"");
        assert!(bad_sandbox.is_err());

        let bad_mdm = MdmPolicy::from_json_str(r#"{"UnknownKey": true}"#);
        assert!(bad_mdm.is_err());
    }

    #[test]
    fn server_url_validation_rules() {
        assert_eq!(
            validate_server_url("https://Lumen.Example.COM:8443/", false, false).unwrap(),
            "https://lumen.example.com:8443"
        );
        // Plaintext HTTP rejected by default even for localhost.
        assert_eq!(
            validate_server_url("http://localhost:47181", false, false),
            Err(ConfigError::InsecureServerUrlDenied)
        );
        // Plaintext HTTP allowed for loopback when explicitly opted in.
        assert_eq!(
            validate_server_url("http://localhost:47181/", true, false).unwrap(),
            "http://localhost:47181"
        );
        assert_eq!(
            validate_server_url("http://127.0.0.1:47181", true, false).unwrap(),
            "http://127.0.0.1:47181"
        );
        // Plaintext HTTP denied for non-loopback even if local-dev flag is true.
        assert_eq!(
            validate_server_url("http://lumen.example.com", true, false),
            Err(ConfigError::InsecureServerUrlDenied)
        );
        // Plaintext HTTP denied when MDM locks ServerUrl.
        assert_eq!(
            validate_server_url("http://localhost:47181", true, true),
            Err(ConfigError::InsecureServerUrlDenied)
        );
        // Path, query, fragment, userinfo, and non-HTTP schemes rejected.
        assert!(validate_server_url("https://lumen.example.com/api", false, false).is_err());
        assert!(validate_server_url("https://lumen.example.com?x=1", false, false).is_err());
        assert!(validate_server_url("https://user:pass@lumen.example.com", false, false).is_err());
        assert!(validate_server_url("file:///etc/passwd", true, false).is_err());
        assert!(validate_server_url("javascript:alert(1)", true, false).is_err());
    }

    #[test]
    fn mdm_server_url_lock_prevents_switching_and_overrides_effective_url() {
        let mdm = MdmPolicy::from_json_str(
            r#"{
                "ServerUrl": "https://locked.corp.example",
                "MinApprovalMode": "confirm_writes",
                "MinSandboxMode": "os_sandboxed",
                "DisableAutoUpdate": true
            }"#,
        )
        .expect("valid MDM json");

        let mut cfg = DesktopConfig::default();
        let profile = ServerProfile::new("Other", "https://other.example.com", false).unwrap();
        assert_eq!(
            cfg.upsert_profile(profile, &mdm),
            Err(ConfigError::ServerUrlLockedByMdm)
        );
        assert_eq!(
            cfg.switch_active_profile("default", &mdm),
            Err(ConfigError::ServerUrlLockedByMdm)
        );
        let active = cfg.active_profile().unwrap();
        assert_eq!(
            mdm.effective_server_url(active).unwrap(),
            "https://locked.corp.example"
        );
    }

    #[test]
    fn config_round_trip_persistence_and_privacy_safe_workspace_wire_view() {
        let dir = TempDir::new().unwrap();
        let cfg_path = dir.path().join("config.json");

        let mut cfg = DesktopConfig::default();
        cfg.active_profile_mut()
            .unwrap()
            .mounted_workspaces
            .push(MountedWorkspace {
                id: "ws_01".to_string(),
                label: "lumen-copilot".to_string(),
                root_path: PathBuf::from("/Users/alice/src/lumen-copilot"),
                read_only: false,
                allow_dotenv: false,
            });
        cfg.save_atomic(&cfg_path).unwrap();

        let loaded = DesktopConfig::load_or_default(&cfg_path).unwrap();
        assert_eq!(loaded, cfg);

        let wire = loaded.active_profile().unwrap().mounted_workspaces[0].to_wire_advertisement();
        let wire_json = serde_json::to_string(&wire).unwrap();
        assert!(!wire_json.contains("/Users/alice"));
        assert!(wire_json.contains("ws_01"));
        assert!(wire_json.contains("lumen-copilot"));
    }

    #[test]
    fn system_mdm_loader_reads_optional_json_override() {
        let dir = TempDir::new().unwrap();
        let mdm_file = dir.path().join("mdm.json");
        fs::write(
            &mdm_file,
            r#"{"AllowLocalExecution": false, "MinApprovalMode": "confirm_all"}"#,
        )
        .unwrap();

        let loader = SystemMdmPolicyLoader::new(Some(mdm_file));
        let policy = loader.load().unwrap();
        assert_eq!(policy.allow_local_execution, Some(false));
        assert_eq!(
            policy.min_approval_mode,
            Some(LocalApprovalMode::ConfirmAll)
        );
    }

    #[test]
    fn mdm_disable_local_mcp_and_effective_approval_mode_helpers_fail_closed() {
        let mut cfg = DesktopConfig::default();
        let default_mdm = MdmPolicy::default();
        assert!(default_mdm.is_local_mcp_allowed());
        assert_eq!(
            cfg.effective_approval_mode(&default_mdm),
            LocalApprovalMode::AutoApprove
        );

        let mdm_disabled = MdmPolicy::from_json_str(
            r#"{
                "DisableLocalMcp": true,
                "MinApprovalMode": "confirm_writes",
                "AllowedLocalMcpBinaries": ["sqlite-mcp"]
            }"#,
        )
        .expect("valid MDM json");
        assert!(!mdm_disabled.is_local_mcp_allowed());
        assert_eq!(
            cfg.effective_approval_mode(&mdm_disabled),
            LocalApprovalMode::ConfirmWrites
        );

        // User raising approval mode tightens even when MDM has no floor.
        cfg.active_profile_mut().unwrap().local_approval_mode = LocalApprovalMode::ConfirmAll;
        assert_eq!(
            cfg.effective_approval_mode(&default_mdm),
            LocalApprovalMode::ConfirmAll
        );

        // AllowLocalMcp=false and AllowLocalExecution=false both disable local MCP fail-closed.
        let mdm_allow_false = MdmPolicy {
            allow_local_mcp: Some(false),
            ..Default::default()
        };
        assert!(!mdm_allow_false.is_local_mcp_allowed());

        let mdm_exec_false = MdmPolicy {
            allow_local_execution: Some(false),
            ..Default::default()
        };
        assert!(!mdm_exec_false.is_local_mcp_allowed());
    }
}
