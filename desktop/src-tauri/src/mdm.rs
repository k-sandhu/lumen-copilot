//! Enterprise MDM policy readers, strict parsers, and minimum-version enforcement
//! (ADR-0045 §9, Issue #1123 AC-3 & AC-N).
//!
//! Supported native enterprise policy stores:
//! - **Windows (Intune / GPO):** `HKLM\Software\Policies\LumenCopilot` (primary) and
//!   `HKLM\SOFTWARE\Policies\LumenCopilot\Desktop` (fallback).
//! - **macOS (Jamf Pro / Kandji / Intune):** `/Library/Managed Preferences/ai.lumencopilot.desktop.plist`
//!   (XML or binary Apple Property List), per-user `/Library/Managed Preferences/<user>/ai.lumencopilot.desktop.plist`,
//!   and `/usr/bin/defaults export` fallback on macOS.
//! - **Environment override (CI / enterprise container / testing):** `LUMEN_MDM_POLICY_PATH`
//!   pointing to a JSON or `.plist` file.
//!
//! All parsers fail closed on unknown keys, invalid types, non-HTTPS `ServerUrl` or
//! `UpdateEndpointUrl`, or malformed `MinAppVersion`. Active MDM restrictions clamp user
//! settings monotonically upward and can never be relaxed by local user configuration.

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};

use semver::Version;
use serde::{Deserialize, Serialize};
use serde_json::{Map as JsonMap, Value as JsonValue};
use url::Url;

use crate::config::{
    validate_server_url, ConfigError, LocalApprovalMode, LocalSandboxMode, MdmPolicy,
    MdmPolicyLoader, ServerProfile, UpdateChannel, MACOS_MDM_PLIST_PATH, WINDOWS_MDM_REGISTRY_KEY,
    WINDOWS_MDM_REGISTRY_LEGACY_KEY,
};

/// Environment variable pointing to an optional MDM policy file (JSON or `.plist`).
pub const MDM_POLICY_ENV_VAR: &str = "LUMEN_MDM_POLICY_PATH";

/// Windows Registry subkey under `HKEY_LOCAL_MACHINE` (primary, Issue #1123 AC-3).
pub const WINDOWS_MDM_REGISTRY_SUBKEY: &str = r"Software\Policies\LumenCopilot";

/// Windows Registry fallback subkey under `HKEY_LOCAL_MACHINE` (ADR-0045 §9).
pub const WINDOWS_MDM_REGISTRY_LEGACY_SUBKEY: &str = r"SOFTWARE\Policies\LumenCopilot\Desktop";

/// macOS Managed Preferences domain identifier (Jamf Pro / Configuration Profile PayloadType).
pub const MACOS_MDM_DOMAIN: &str = "ai.lumencopilot.desktop";

/// Provenance of the active enterprise MDM policy loaded at startup.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", content = "location", rename_all = "snake_case")]
pub enum MdmPolicySource {
    None,
    EnvPolicyFile(PathBuf),
    WindowsRegistry(String),
    MacOsManagedPlist(PathBuf),
    MacOsDefaultsDomain(String),
    CustomLoader,
}

/// Loaded enterprise MDM policy paired with its provenance metadata.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LoadedMdmPolicy {
    pub policy: MdmPolicy,
    pub source: MdmPolicySource,
    pub active: bool,
}

/// Result of comparing the installed desktop version against MDM `MinAppVersion`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct MinVersionStatus {
    pub current_version: String,
    pub min_required_version: Option<String>,
    pub compliant: bool,
    pub reason: Option<String>,
}

/// Sanitized MDM governance snapshot returned to the WebView by `get_mdm_policy_status`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct MdmPolicyStatus {
    pub managed: bool,
    pub source: MdmPolicySource,
    pub server_url_locked: bool,
    pub locked_server_url: Option<String>,
    pub local_execution_allowed: bool,
    pub local_mcp_allowed: bool,
    pub min_approval_mode: Option<LocalApprovalMode>,
    pub min_sandbox_mode: Option<LocalSandboxMode>,
    pub effective_approval_mode: LocalApprovalMode,
    pub effective_sandbox_mode: LocalSandboxMode,
    pub allowed_workspace_prefixes_count: usize,
    pub denied_path_globs_count: usize,
    pub allowed_local_mcp_binaries_count: usize,
    pub auto_update_disabled: bool,
    pub auto_update_channel: Option<UpdateChannel>,
    pub update_endpoint_url: Option<String>,
    pub min_version_status: MinVersionStatus,
}

/// Typed representation of a Windows Registry value used for cross-platform parsing and tests.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RegistryValue {
    String(String),
    Dword(u32),
    MultiString(Vec<String>),
}

/// Validates all constrained fields on an `MdmPolicy` fail-closed.
pub fn validate_mdm_policy(policy: &MdmPolicy) -> Result<(), ConfigError> {
    if let Some(ref locked_url) = policy.server_url {
        validate_server_url(locked_url, false, true)?;
    }
    if let Some(ref min_ver) = policy.min_app_version {
        let trimmed = min_ver.trim();
        if trimmed.is_empty() {
            return Err(ConfigError::InvalidVersion(min_ver.clone()));
        }
        Version::parse(trimmed).map_err(|_| ConfigError::InvalidVersion(min_ver.clone()))?;
    }
    if let Some(ref endpoint) = policy.update_endpoint_url {
        validate_https_update_endpoint_url(endpoint)?;
    }
    for prefix in &policy.allowed_workspace_prefixes {
        let raw = prefix.to_string_lossy();
        if raw.trim().is_empty() || raw.contains('\0') {
            return Err(ConfigError::InvalidMdmPolicy(
                "AllowedWorkspacePrefixes contains an empty or NUL-containing path".to_string(),
            ));
        }
    }
    for glob in &policy.denied_path_globs {
        if glob.trim().is_empty() || glob.contains('\0') {
            return Err(ConfigError::InvalidMdmPolicy(
                "DeniedPathGlobs contains an empty or NUL-containing pattern".to_string(),
            ));
        }
    }
    for bin in &policy.allowed_local_mcp_binaries {
        if bin.trim().is_empty() || bin.contains('\0') {
            return Err(ConfigError::InvalidMdmPolicy(
                "AllowedLocalMcpBinaries contains an empty or NUL-containing entry".to_string(),
            ));
        }
    }
    Ok(())
}

/// Validates an MDM-configured `UpdateEndpointUrl`: strictly `https://`, no credentials,
/// no fragment, and non-empty host.
pub fn validate_https_update_endpoint_url(raw: &str) -> Result<Url, ConfigError> {
    let trimmed = raw.trim();
    let parsed = Url::parse(trimmed).map_err(|e| {
        ConfigError::InvalidMdmPolicy(format!("invalid UpdateEndpointUrl '{trimmed}': {e}"))
    })?;
    if parsed.scheme() != "https" {
        return Err(ConfigError::InvalidMdmPolicy(format!(
            "UpdateEndpointUrl must use https:// (got '{}')",
            parsed.scheme()
        )));
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(ConfigError::InvalidMdmPolicy(
            "UpdateEndpointUrl must not contain embedded credentials".to_string(),
        ));
    }
    if parsed.fragment().is_some() {
        return Err(ConfigError::InvalidMdmPolicy(
            "UpdateEndpointUrl must not contain a URL fragment".to_string(),
        ));
    }
    if parsed.host().is_none() {
        return Err(ConfigError::InvalidMdmPolicy(
            "UpdateEndpointUrl is missing a host".to_string(),
        ));
    }
    Ok(parsed)
}

/// Strictly parses an MDM policy JSON document (`deny_unknown_fields` + semantic validation).
pub fn parse_mdm_policy_json(raw: &str) -> Result<MdmPolicy, ConfigError> {
    let policy: MdmPolicy =
        serde_json::from_str(raw).map_err(|e| ConfigError::Serialization(e.to_string()))?;
    validate_mdm_policy(&policy)?;
    Ok(policy)
}

/// Strictly parses an Apple Property List (XML or binary `.plist`) into an `MdmPolicy`.
///
/// Fails closed on non-dictionary roots, unsupported plist types, unknown policy keys,
/// or invalid field values.
pub fn parse_mdm_policy_plist_bytes(bytes: &[u8]) -> Result<MdmPolicy, ConfigError> {
    let value = plist::from_bytes::<plist::Value>(bytes).map_err(|e| {
        ConfigError::InvalidMdmPolicy(format!(
            "failed to parse macOS Managed Preferences plist: {e}"
        ))
    })?;
    let dict = value.into_dictionary().ok_or_else(|| {
        ConfigError::InvalidMdmPolicy(
            "macOS Managed Preferences plist root must be a dictionary".to_string(),
        )
    })?;

    let mut json_map = JsonMap::with_capacity(dict.len());
    for (key, val) in dict {
        json_map.insert(key.clone(), plist_value_to_json(&key, val)?);
    }

    let policy: MdmPolicy = serde_json::from_value(JsonValue::Object(json_map))
        .map_err(|e| ConfigError::InvalidMdmPolicy(format!("invalid plist policy schema: {e}")))?;
    validate_mdm_policy(&policy)?;
    Ok(policy)
}

fn plist_value_to_json(key: &str, value: plist::Value) -> Result<JsonValue, ConfigError> {
    match value {
        plist::Value::Boolean(b) => Ok(JsonValue::Bool(b)),
        plist::Value::String(s) => Ok(JsonValue::String(s)),
        plist::Value::Array(items) => {
            let mut out = Vec::with_capacity(items.len());
            for item in items {
                match item {
                    plist::Value::String(s) => out.push(JsonValue::String(s)),
                    other => {
                        return Err(ConfigError::InvalidMdmPolicy(format!(
                            "plist array key '{key}' contains non-string element ({other:?})"
                        )));
                    }
                }
            }
            Ok(JsonValue::Array(out))
        }
        plist::Value::Integer(int) => {
            // Jamf / CFPreferences payloads occasionally encode booleans as integer 0/1.
            if is_bool_policy_key(key) {
                match int.as_unsigned() {
                    Some(0) => Ok(JsonValue::Bool(false)),
                    Some(1) => Ok(JsonValue::Bool(true)),
                    _ => Err(ConfigError::InvalidMdmPolicy(format!(
                        "plist boolean key '{key}' must be boolean or 0/1 integer"
                    ))),
                }
            } else {
                Err(ConfigError::InvalidMdmPolicy(format!(
                    "unexpected integer value for plist key '{key}'"
                )))
            }
        }
        other => Err(ConfigError::InvalidMdmPolicy(format!(
            "unsupported plist value type for key '{key}' ({other:?})"
        ))),
    }
}

/// Strictly parses a Windows Registry value map (`HKLM\Software\Policies\LumenCopilot`) into
/// an `MdmPolicy`.
///
/// Type rules (fail-closed):
/// - Boolean keys (`AllowLocalExecution`, `DisableLocalExec`, `AllowLocalMcp`, `DisableLocalMcp`,
///   `DisableAutoUpdate`) accept `REG_DWORD` `0` or `1` (rejecting any other integer or string).
/// - String/enum keys (`ServerUrl`, `MinApprovalMode`, `MinSandboxMode`, `AutoUpdateChannel`,
///   `UpdateEndpointUrl`, `MinAppVersion`) accept `REG_SZ`.
/// - List keys (`AllowedWorkspacePrefixes`, `DeniedPathGlobs`, `AllowedLocalMcpBinaries`) accept
///   `REG_MULTI_SZ` OR a valid JSON string array stored in `REG_SZ` (for Intune OMA-URI policies).
/// - Unknown keys fail closed.
pub fn parse_mdm_policy_registry_values(
    values: &BTreeMap<String, RegistryValue>,
) -> Result<MdmPolicy, ConfigError> {
    let mut json_map = JsonMap::with_capacity(values.len());
    for (key, reg_val) in values {
        let json_val = match key.as_str() {
            "AllowLocalExecution"
            | "DisableLocalExec"
            | "AllowLocalMcp"
            | "DisableLocalMcp"
            | "DisableAutoUpdate" => match reg_val {
                RegistryValue::Dword(0) => JsonValue::Bool(false),
                RegistryValue::Dword(1) => JsonValue::Bool(true),
                RegistryValue::Dword(other) => {
                    return Err(ConfigError::InvalidMdmPolicy(format!(
                        "Windows Registry DWORD key '{key}' must be 0 or 1 (got {other})"
                    )));
                }
                other => {
                    return Err(ConfigError::InvalidMdmPolicy(format!(
                        "Windows Registry boolean key '{key}' must be REG_DWORD (got {other:?})"
                    )));
                }
            },
            "ServerUrl" | "MinApprovalMode" | "MinSandboxMode" | "AutoUpdateChannel"
            | "UpdateEndpointUrl" | "MinAppVersion" => match reg_val {
                RegistryValue::String(s) => JsonValue::String(s.clone()),
                other => {
                    return Err(ConfigError::InvalidMdmPolicy(format!(
                        "Windows Registry string key '{key}' must be REG_SZ (got {other:?})"
                    )));
                }
            },
            "AllowedWorkspacePrefixes" | "DeniedPathGlobs" | "AllowedLocalMcpBinaries" => {
                match reg_val {
                    RegistryValue::MultiString(items) => {
                        JsonValue::Array(items.iter().cloned().map(JsonValue::String).collect())
                    }
                    RegistryValue::String(raw) => {
                        let parsed: Vec<String> = serde_json::from_str(raw).map_err(|e| {
                            ConfigError::InvalidMdmPolicy(format!(
                                "Windows Registry list key '{key}' REG_SZ must be a valid JSON string array: {e}"
                            ))
                        })?;
                        JsonValue::Array(parsed.into_iter().map(JsonValue::String).collect())
                    }
                    other => {
                        return Err(ConfigError::InvalidMdmPolicy(format!(
                            "Windows Registry list key '{key}' must be REG_MULTI_SZ or JSON array REG_SZ (got {other:?})"
                        )));
                    }
                }
            }
            unknown => {
                return Err(ConfigError::InvalidMdmPolicy(format!(
                    "unknown enterprise MDM policy registry value '{unknown}'"
                )));
            }
        };
        json_map.insert(key.clone(), json_val);
    }

    let policy: MdmPolicy = serde_json::from_value(JsonValue::Object(json_map)).map_err(|e| {
        ConfigError::InvalidMdmPolicy(format!("invalid Windows Registry policy schema: {e}"))
    })?;
    validate_mdm_policy(&policy)?;
    Ok(policy)
}

fn is_bool_policy_key(key: &str) -> bool {
    matches!(
        key,
        "AllowLocalExecution"
            | "DisableLocalExec"
            | "AllowLocalMcp"
            | "DisableLocalMcp"
            | "DisableAutoUpdate"
    )
}

/// Evaluates whether `current_version` satisfies the MDM policy's `min_app_version`.
pub fn evaluate_min_app_version(
    policy: &MdmPolicy,
    current_version: &str,
) -> Result<MinVersionStatus, ConfigError> {
    let current = Version::parse(current_version.trim())
        .map_err(|_| ConfigError::InvalidVersion(current_version.to_string()))?;

    let Some(ref min_raw) = policy.min_app_version else {
        return Ok(MinVersionStatus {
            current_version: current.to_string(),
            min_required_version: None,
            compliant: true,
            reason: None,
        });
    };

    let required =
        Version::parse(min_raw.trim()).map_err(|_| ConfigError::InvalidVersion(min_raw.clone()))?;

    if current < required {
        Ok(MinVersionStatus {
            current_version: current.to_string(),
            min_required_version: Some(required.to_string()),
            compliant: false,
            reason: Some(format!(
                "installed desktop version {current} is below enterprise MDM minimum required version {required}"
            )),
        })
    } else {
        Ok(MinVersionStatus {
            current_version: current.to_string(),
            min_required_version: Some(required.to_string()),
            compliant: true,
            reason: None,
        })
    }
}

/// Fail-closed enforcement gate returning `Err(ConfigError::BelowMinimumVersion)` when the
/// installed desktop version is older than MDM `MinAppVersion`.
pub fn require_min_app_version(
    policy: &MdmPolicy,
    current_version: &str,
) -> Result<MinVersionStatus, ConfigError> {
    let status = evaluate_min_app_version(policy, current_version)?;
    if !status.compliant {
        return Err(ConfigError::BelowMinimumVersion {
            current: status.current_version,
            required: status.min_required_version.unwrap_or_default(),
        });
    }
    Ok(status)
}

/// Builds a sanitized `MdmPolicyStatus` snapshot for UI/IPC exposure.
pub fn build_mdm_policy_status(
    policy: &MdmPolicy,
    source: &MdmPolicySource,
    profile: &ServerProfile,
    current_version: &str,
) -> Result<MdmPolicyStatus, ConfigError> {
    let posture = policy.resolve_effective_posture(profile, None, None, None, None);
    let min_version_status = evaluate_min_app_version(policy, current_version)?;
    Ok(MdmPolicyStatus {
        managed: policy.is_active() || !matches!(source, MdmPolicySource::None),
        source: source.clone(),
        server_url_locked: posture.server_url_locked,
        locked_server_url: policy.server_url.clone(),
        local_execution_allowed: posture.local_execution_allowed,
        local_mcp_allowed: posture.local_mcp_allowed,
        min_approval_mode: policy.min_approval_mode,
        min_sandbox_mode: policy.min_sandbox_mode,
        effective_approval_mode: posture.effective_approval_mode,
        effective_sandbox_mode: posture.effective_sandbox_mode,
        allowed_workspace_prefixes_count: policy.allowed_workspace_prefixes.len(),
        denied_path_globs_count: policy.denied_path_globs.len(),
        allowed_local_mcp_binaries_count: policy.allowed_local_mcp_binaries.len(),
        auto_update_disabled: posture.auto_update_disabled,
        auto_update_channel: policy.auto_update_channel,
        update_endpoint_url: policy.update_endpoint_url.clone(),
        min_version_status,
    })
}

/// Real OS enterprise MDM policy loader (Windows Registry HKLM + macOS Managed Preferences +
/// optional file override via `LUMEN_MDM_POLICY_PATH`).
#[derive(Debug, Clone)]
pub struct SystemMdmPolicyLoader {
    override_policy_path: Option<PathBuf>,
    macos_plist_path: PathBuf,
    read_os_store: bool,
}

impl Default for SystemMdmPolicyLoader {
    fn default() -> Self {
        Self {
            override_policy_path: None,
            macos_plist_path: PathBuf::from(MACOS_MDM_PLIST_PATH),
            read_os_store: true,
        }
    }
}

impl SystemMdmPolicyLoader {
    /// Creates a loader with an optional override policy file (JSON or `.plist`).
    ///
    /// When `override_policy_path` is `Some(...)`, that file is read if present; when `None`,
    /// the loader inspects the native OS MDM store (`HKLM\Software\Policies\LumenCopilot` on
    /// Windows, `/Library/Managed Preferences/ai.lumencopilot.desktop.plist` on macOS).
    pub fn new(override_policy_path: Option<PathBuf>) -> Self {
        Self {
            override_policy_path,
            macos_plist_path: PathBuf::from(MACOS_MDM_PLIST_PATH),
            read_os_store: true,
        }
    }

    /// Creates a loader configured from `LUMEN_MDM_POLICY_PATH` plus native OS MDM readers.
    pub fn from_env() -> Self {
        let path = std::env::var_os(MDM_POLICY_ENV_VAR).map(PathBuf::from);
        Self::new(path)
    }

    /// Creates a loader with explicit paths and control over whether the host OS policy store
    /// is queried (useful for isolated unit tests).
    pub fn with_options(
        override_policy_path: Option<PathBuf>,
        macos_plist_path: PathBuf,
        read_os_store: bool,
    ) -> Self {
        Self {
            override_policy_path,
            macos_plist_path,
            read_os_store,
        }
    }

    fn load_file(path: &Path) -> Result<MdmPolicy, ConfigError> {
        let is_plist = path
            .extension()
            .and_then(|e| e.to_str())
            .is_some_and(|e| e.eq_ignore_ascii_case("plist"));
        if is_plist {
            let bytes = fs::read(path).map_err(|e| ConfigError::Io(e.to_string()))?;
            parse_mdm_policy_plist_bytes(&bytes)
        } else {
            let raw = fs::read_to_string(path).map_err(|e| ConfigError::Io(e.to_string()))?;
            parse_mdm_policy_json(&raw)
        }
    }
}

impl MdmPolicyLoader for SystemMdmPolicyLoader {
    fn load(&self) -> Result<MdmPolicy, ConfigError> {
        Ok(self.load_with_source()?.policy)
    }

    fn load_with_source(&self) -> Result<LoadedMdmPolicy, ConfigError> {
        if let Some(ref path) = self.override_policy_path {
            if path.exists() {
                let policy = Self::load_file(path)?;
                let active = policy.is_active();
                return Ok(LoadedMdmPolicy {
                    policy,
                    source: MdmPolicySource::EnvPolicyFile(path.clone()),
                    active,
                });
            }
        }

        if self.read_os_store {
            if let Some(loaded) = load_native_os_mdm_policy(&self.macos_plist_path)? {
                return Ok(loaded);
            }
        }

        Ok(LoadedMdmPolicy {
            policy: MdmPolicy::default(),
            source: MdmPolicySource::None,
            active: false,
        })
    }
}

#[cfg(target_os = "windows")]
fn load_native_os_mdm_policy(
    _macos_plist_path: &Path,
) -> Result<Option<LoadedMdmPolicy>, ConfigError> {
    read_windows_registry_policy()
}

#[cfg(target_os = "macos")]
fn load_native_os_mdm_policy(
    macos_plist_path: &Path,
) -> Result<Option<LoadedMdmPolicy>, ConfigError> {
    read_macos_managed_preferences_policy(macos_plist_path)
}

#[cfg(not(any(target_os = "windows", target_os = "macos")))]
fn load_native_os_mdm_policy(
    _macos_plist_path: &Path,
) -> Result<Option<LoadedMdmPolicy>, ConfigError> {
    Ok(None)
}

#[cfg(target_os = "windows")]
mod windows_registry {
    use super::*;
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;

    use windows_sys::Win32::Foundation::{
        ERROR_FILE_NOT_FOUND, ERROR_MORE_DATA, ERROR_NO_MORE_ITEMS, ERROR_SUCCESS,
    };
    use windows_sys::Win32::System::Registry::{
        RegCloseKey, RegEnumValueW, RegOpenKeyExW, HKEY, HKEY_LOCAL_MACHINE, KEY_READ,
        KEY_WOW64_64KEY, REG_DWORD, REG_EXPAND_SZ, REG_MULTI_SZ, REG_SZ, REG_VALUE_TYPE,
    };

    const MAX_VALUE_NAME_CHARS: usize = 16_384;
    const MAX_VALUE_DATA_BYTES: usize = 1024 * 1024;

    struct RegKeyGuard(HKEY);

    impl Drop for RegKeyGuard {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe {
                    RegCloseKey(self.0);
                }
            }
        }
    }

    pub fn read_windows_registry_policy() -> Result<Option<LoadedMdmPolicy>, ConfigError> {
        let candidates = [
            (WINDOWS_MDM_REGISTRY_SUBKEY, WINDOWS_MDM_REGISTRY_KEY),
            (
                WINDOWS_MDM_REGISTRY_LEGACY_SUBKEY,
                WINDOWS_MDM_REGISTRY_LEGACY_KEY,
            ),
        ];

        for (subkey, display_path) in candidates {
            if let Some(values) = read_registry_values(HKEY_LOCAL_MACHINE, subkey)? {
                if values.is_empty() {
                    continue;
                }
                let policy = parse_mdm_policy_registry_values(&values)?;
                let active = policy.is_active();
                return Ok(Some(LoadedMdmPolicy {
                    policy,
                    source: MdmPolicySource::WindowsRegistry(display_path.to_string()),
                    active,
                }));
            }
        }
        Ok(None)
    }

    pub(super) fn read_registry_values(
        root: HKEY,
        subkey: &str,
    ) -> Result<Option<BTreeMap<String, RegistryValue>>, ConfigError> {
        let wide_subkey: Vec<u16> = OsStr::new(subkey)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();

        let mut hkey: HKEY = std::ptr::null_mut();
        let status = unsafe {
            RegOpenKeyExW(
                root,
                wide_subkey.as_ptr(),
                0,
                KEY_READ | KEY_WOW64_64KEY,
                &mut hkey,
            )
        };
        if status == ERROR_FILE_NOT_FOUND {
            return Ok(None);
        }
        if status != ERROR_SUCCESS {
            return Err(ConfigError::Io(format!(
                "failed to open Windows Registry key '{subkey}' (Win32 error {status})"
            )));
        }

        let guard = RegKeyGuard(hkey);
        let mut values = BTreeMap::new();
        let mut index: u32 = 0;

        loop {
            let mut name_buf = vec![0u16; 256];
            let mut data_buf = vec![0u8; 4096];
            let mut value_type: REG_VALUE_TYPE = 0;

            let (name_len, data_len) = loop {
                let mut name_len = name_buf.len() as u32;
                let mut data_len = data_buf.len() as u32;
                let res = unsafe {
                    RegEnumValueW(
                        guard.0,
                        index,
                        name_buf.as_mut_ptr(),
                        &mut name_len,
                        std::ptr::null(),
                        &mut value_type,
                        data_buf.as_mut_ptr(),
                        &mut data_len,
                    )
                };
                if res == ERROR_NO_MORE_ITEMS {
                    return Ok(Some(values));
                }
                if res == ERROR_MORE_DATA {
                    let next_name_len = (name_buf.len() * 2).min(MAX_VALUE_NAME_CHARS);
                    let next_data_len = (data_len as usize).max(data_buf.len() * 2);
                    if next_data_len > MAX_VALUE_DATA_BYTES {
                        return Err(ConfigError::InvalidMdmPolicy(format!(
                            "Windows Registry policy value exceeds maximum size ({MAX_VALUE_DATA_BYTES} bytes)"
                        )));
                    }
                    name_buf.resize(next_name_len, 0);
                    data_buf.resize(next_data_len, 0);
                    continue;
                }
                if res != ERROR_SUCCESS {
                    return Err(ConfigError::Io(format!(
                        "failed to enumerate Windows Registry key '{subkey}' at index {index} (Win32 error {res})"
                    )));
                }
                break (name_len as usize, data_len as usize);
            };

            let name = String::from_utf16_lossy(&name_buf[..name_len]);
            let data = &data_buf[..data_len];
            // Ignore empty unnamed default value if present.
            if name.is_empty() && data.is_empty() {
                index += 1;
                continue;
            }

            let decoded = decode_registry_value(&name, value_type, data)?;
            values.insert(name, decoded);
            index += 1;
        }
    }

    fn decode_registry_value(
        name: &str,
        value_type: REG_VALUE_TYPE,
        data: &[u8],
    ) -> Result<RegistryValue, ConfigError> {
        match value_type {
            REG_SZ | REG_EXPAND_SZ => {
                if data.len() % 2 != 0 {
                    return Err(ConfigError::InvalidMdmPolicy(format!(
                        "Windows Registry string value '{name}' has odd byte length"
                    )));
                }
                let units: Vec<u16> = data
                    .chunks_exact(2)
                    .map(|c| u16::from_le_bytes([c[0], c[1]]))
                    .collect();
                let s = String::from_utf16_lossy(&units)
                    .trim_end_matches('\0')
                    .to_string();
                Ok(RegistryValue::String(s))
            }
            REG_DWORD => {
                if data.len() != 4 {
                    return Err(ConfigError::InvalidMdmPolicy(format!(
                        "Windows Registry DWORD value '{name}' has invalid byte length {}",
                        data.len()
                    )));
                }
                Ok(RegistryValue::Dword(u32::from_le_bytes([
                    data[0], data[1], data[2], data[3],
                ])))
            }
            REG_MULTI_SZ => {
                if data.len() % 2 != 0 {
                    return Err(ConfigError::InvalidMdmPolicy(format!(
                        "Windows Registry MULTI_SZ value '{name}' has odd byte length"
                    )));
                }
                let units: Vec<u16> = data
                    .chunks_exact(2)
                    .map(|c| u16::from_le_bytes([c[0], c[1]]))
                    .collect();
                let items: Vec<String> = units
                    .split(|&u| u == 0)
                    .filter(|slice| !slice.is_empty())
                    .map(String::from_utf16_lossy)
                    .collect();
                Ok(RegistryValue::MultiString(items))
            }
            other => Err(ConfigError::InvalidMdmPolicy(format!(
                "unsupported Windows Registry value type {other} for policy key '{name}'"
            ))),
        }
    }
}

#[cfg(target_os = "windows")]
use windows_registry::read_windows_registry_policy;

#[cfg(target_os = "macos")]
fn read_macos_managed_preferences_policy(
    primary_plist_path: &Path,
) -> Result<Option<LoadedMdmPolicy>, ConfigError> {
    let mut candidate_paths = vec![primary_plist_path.to_path_buf()];
    if let Ok(user) = std::env::var("USER") {
        let trimmed = user.trim();
        if !trimmed.is_empty() && !trimmed.contains('/') && !trimmed.contains("..") {
            candidate_paths.push(
                PathBuf::from("/Library/Managed Preferences")
                    .join(trimmed)
                    .join(format!("{MACOS_MDM_DOMAIN}.plist")),
            );
        }
    }

    for path in candidate_paths {
        if path.exists() {
            let bytes = fs::read(&path).map_err(|e| ConfigError::Io(e.to_string()))?;
            let policy = parse_mdm_policy_plist_bytes(&bytes)?;
            let active = policy.is_active();
            return Ok(Some(LoadedMdmPolicy {
                policy,
                source: MdmPolicySource::MacOsManagedPlist(path),
                active,
            }));
        }
    }

    // Fallback: query macOS `defaults export` strictly against the root-owned Managed Preferences
    // domain path (never against user-writable ~/Library/Preferences).
    let managed_domain_path = primary_plist_path.with_extension("");
    if managed_domain_path.with_extension("plist").exists() {
        let output = std::process::Command::new("/usr/bin/defaults")
            .args([
                "export",
                managed_domain_path.to_string_lossy().as_ref(),
                "-",
            ])
            .output()
            .map_err(|e| ConfigError::Io(format!("failed to invoke macOS defaults: {e}")))?;
        if output.status.success() && !output.stdout.is_empty() {
            let policy = parse_mdm_policy_plist_bytes(&output.stdout)?;
            let active = policy.is_active();
            return Ok(Some(LoadedMdmPolicy {
                policy,
                source: MdmPolicySource::MacOsDefaultsDomain(MACOS_MDM_DOMAIN.to_string()),
                active,
            }));
        }
    }

    Ok(None)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::DesktopConfig;
    use tempfile::TempDir;

    #[test]
    fn strict_json_mdm_parser_accepts_full_enterprise_policy() {
        let raw = r#"{
            "ServerUrl": "https://lumen.corp.example",
            "AllowLocalExecution": true,
            "DisableLocalExec": false,
            "MinApprovalMode": "confirm_writes",
            "MinSandboxMode": "os_sandboxed",
            "AllowedWorkspacePrefixes": ["/Users/alice/work", "C:\\Work"],
            "DeniedPathGlobs": ["**/secrets/**"],
            "AllowLocalMcp": false,
            "DisableLocalMcp": true,
            "AllowedLocalMcpBinaries": ["sqlite-mcp"],
            "DisableAutoUpdate": false,
            "AutoUpdateChannel": "enterprise",
            "UpdateEndpointUrl": "https://updates.corp.example/lumen/latest.json",
            "MinAppVersion": "0.2.0"
        }"#;

        let policy = parse_mdm_policy_json(raw).expect("valid enterprise MDM JSON");
        assert!(policy.is_active());
        assert_eq!(
            policy.server_url.as_deref(),
            Some("https://lumen.corp.example")
        );
        assert_eq!(
            policy.min_approval_mode,
            Some(LocalApprovalMode::ConfirmWrites)
        );
        assert_eq!(policy.min_sandbox_mode, Some(LocalSandboxMode::OsSandboxed));
        assert_eq!(policy.auto_update_channel, Some(UpdateChannel::Enterprise));
        assert_eq!(policy.min_app_version.as_deref(), Some("0.2.0"));
        assert!(!policy.is_local_mcp_allowed());
        assert!(!policy.is_local_exec_disabled());
    }

    #[test]
    fn strict_json_mdm_parser_fails_closed_on_unknown_keys_and_invalid_values() {
        // Typo in policy key must fail closed rather than silently dropping a restriction.
        assert!(parse_mdm_policy_json(r#"{"MinAprovalMode": "confirm_all"}"#).is_err());
        // Plaintext HTTP ServerUrl rejected even for localhost.
        assert!(parse_mdm_policy_json(r#"{"ServerUrl": "http://localhost:47181"}"#).is_err());
        // Plaintext HTTP UpdateEndpointUrl rejected.
        assert!(parse_mdm_policy_json(
            r#"{"UpdateEndpointUrl": "http://updates.corp.example/latest.json"}"#
        )
        .is_err());
        // Malformed SemVer MinAppVersion rejected.
        assert!(parse_mdm_policy_json(r#"{"MinAppVersion": "not-a-semver"}"#).is_err());
        // Unknown update channel rejected.
        assert!(parse_mdm_policy_json(r#"{"AutoUpdateChannel": "nightly"}"#).is_err());
    }

    #[test]
    fn macos_xml_and_binary_plist_parsers_support_jamf_managed_preferences() {
        let xml_plist = br#"<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>ServerUrl</key>
    <string>https://lumen.jamf.example</string>
    <key>AllowLocalExecution</key>
    <true/>
    <key>DisableLocalExec</key>
    <false/>
    <key>MinApprovalMode</key>
    <string>confirm_all</string>
    <key>MinSandboxMode</key>
    <string>os_sandboxed</string>
    <key>AllowedWorkspacePrefixes</key>
    <array>
        <string>/Users/corp/repos</string>
    </array>
    <key>DeniedPathGlobs</key>
    <array>
        <string>**/*.pem</string>
    </array>
    <key>AllowLocalMcp</key>
    <false/>
    <key>DisableAutoUpdate</key>
    <true/>
    <key>AutoUpdateChannel</key>
    <string>stable</string>
    <key>MinAppVersion</key>
    <string>0.3.0</string>
</dict>
</plist>"#;

        let parsed_xml = parse_mdm_policy_plist_bytes(xml_plist).expect("valid XML plist");
        assert_eq!(
            parsed_xml.server_url.as_deref(),
            Some("https://lumen.jamf.example")
        );
        assert_eq!(
            parsed_xml.min_approval_mode,
            Some(LocalApprovalMode::ConfirmAll)
        );
        assert_eq!(
            parsed_xml.min_sandbox_mode,
            Some(LocalSandboxMode::OsSandboxed)
        );
        assert_eq!(parsed_xml.disable_auto_update, Some(true));
        assert_eq!(parsed_xml.auto_update_channel, Some(UpdateChannel::Stable));
        assert_eq!(parsed_xml.min_app_version.as_deref(), Some("0.3.0"));
        assert!(!parsed_xml.is_local_mcp_allowed());

        // Round-trip the exact same plist as Apple binary plist (`bplist00`) and verify parity.
        let plist_val = plist::from_bytes::<plist::Value>(xml_plist).unwrap();
        let mut binary_buf = Vec::new();
        plist::to_writer_binary(&mut binary_buf, &plist_val).unwrap();
        assert!(binary_buf.starts_with(b"bplist"));

        let parsed_bin = parse_mdm_policy_plist_bytes(&binary_buf).expect("valid binary plist");
        assert_eq!(parsed_bin, parsed_xml);
    }

    #[test]
    fn macos_plist_parser_fails_closed_on_unknown_keys_and_bad_types() {
        let unknown_key = br#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict><key>UnknownJamfKey</key><true/></dict></plist>"#;
        assert!(parse_mdm_policy_plist_bytes(unknown_key).is_err());

        let non_dict_root = br#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><array><string>bad</string></array></plist>"#;
        assert!(parse_mdm_policy_plist_bytes(non_dict_root).is_err());

        let insecure_server = br#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict><key>ServerUrl</key><string>http://corp.example</string></dict></plist>"#;
        assert!(parse_mdm_policy_plist_bytes(insecure_server).is_err());

        let bad_bool_int = br#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict><key>DisableAutoUpdate</key><integer>2</integer></dict></plist>"#;
        assert!(parse_mdm_policy_plist_bytes(bad_bool_int).is_err());
    }

    #[test]
    fn windows_registry_parser_supports_intune_gpo_types_and_fails_closed() {
        let mut values = BTreeMap::new();
        values.insert(
            "ServerUrl".to_string(),
            RegistryValue::String("https://lumen.intune.example".to_string()),
        );
        values.insert("AllowLocalExecution".to_string(), RegistryValue::Dword(1));
        values.insert("DisableLocalExec".to_string(), RegistryValue::Dword(0));
        values.insert("DisableLocalMcp".to_string(), RegistryValue::Dword(1));
        values.insert(
            "MinApprovalMode".to_string(),
            RegistryValue::String("confirm_writes".to_string()),
        );
        values.insert(
            "MinSandboxMode".to_string(),
            RegistryValue::String("os_sandboxed".to_string()),
        );
        values.insert(
            "AllowedWorkspacePrefixes".to_string(),
            RegistryValue::MultiString(vec![r"C:\CorpWork".to_string()]),
        );
        // Intune OMA-URI string array fallback (JSON array in REG_SZ).
        values.insert(
            "DeniedPathGlobs".to_string(),
            RegistryValue::String(r#"["**/.secrets/**","**/*.pfx"]"#.to_string()),
        );
        values.insert("DisableAutoUpdate".to_string(), RegistryValue::Dword(0));
        values.insert(
            "AutoUpdateChannel".to_string(),
            RegistryValue::String("enterprise".to_string()),
        );
        values.insert(
            "MinAppVersion".to_string(),
            RegistryValue::String("0.5.0".to_string()),
        );

        let policy = parse_mdm_policy_registry_values(&values).expect("valid registry policy");
        assert_eq!(
            policy.server_url.as_deref(),
            Some("https://lumen.intune.example")
        );
        assert_eq!(
            policy.min_approval_mode,
            Some(LocalApprovalMode::ConfirmWrites)
        );
        assert_eq!(policy.min_sandbox_mode, Some(LocalSandboxMode::OsSandboxed));
        assert_eq!(
            policy.allowed_workspace_prefixes,
            vec![PathBuf::from(r"C:\CorpWork")]
        );
        assert_eq!(
            policy.denied_path_globs,
            vec!["**/.secrets/**".to_string(), "**/*.pfx".to_string()]
        );
        assert!(!policy.is_local_mcp_allowed());
        assert_eq!(policy.auto_update_channel, Some(UpdateChannel::Enterprise));
        assert_eq!(policy.min_app_version.as_deref(), Some("0.5.0"));

        // Negative: DWORD value outside {0, 1} must fail closed.
        let mut bad_dword = BTreeMap::new();
        bad_dword.insert("DisableLocalExec".to_string(), RegistryValue::Dword(2));
        assert!(parse_mdm_policy_registry_values(&bad_dword).is_err());

        // Negative: String passed for boolean key must fail closed.
        let mut wrong_type = BTreeMap::new();
        wrong_type.insert(
            "DisableAutoUpdate".to_string(),
            RegistryValue::String("true".to_string()),
        );
        assert!(parse_mdm_policy_registry_values(&wrong_type).is_err());

        // Negative: Unknown registry value name must fail closed.
        let mut unknown_reg = BTreeMap::new();
        unknown_reg.insert("UnexpectedKey".to_string(), RegistryValue::Dword(1));
        assert!(parse_mdm_policy_registry_values(&unknown_reg).is_err());
    }

    #[test]
    fn user_config_can_never_relax_active_mdm_policy_and_min_version_is_enforced() {
        let mdm = parse_mdm_policy_json(
            r#"{
                "ServerUrl": "https://locked.corp.example",
                "MinApprovalMode": "confirm_writes",
                "MinSandboxMode": "os_sandboxed",
                "DisableLocalExec": true,
                "DisableLocalMcp": true,
                "DisableAutoUpdate": true,
                "AutoUpdateChannel": "enterprise",
                "MinAppVersion": "0.2.0"
            }"#,
        )
        .expect("valid strict MDM policy");

        // User attempts to configure the most permissive settings and an alternate server URL.
        let mut cfg = DesktopConfig::default();
        let active = cfg.active_profile_mut().unwrap();
        active.local_approval_mode = LocalApprovalMode::AutoApprove;
        active.local_sandbox_mode = LocalSandboxMode::WorkspaceScoped;
        active.server_url = "http://localhost:47181".to_string();
        active.allow_insecure_local_dev = true;

        // Effective posture clamps monotonically upward to MDM floors; user cannot weaken it.
        let posture = mdm.resolve_effective_posture(
            active,
            Some(LocalApprovalMode::AutoApprove),
            Some(LocalSandboxMode::WorkspaceScoped),
            None,
            None,
        );
        assert_eq!(
            posture.effective_approval_mode,
            LocalApprovalMode::ConfirmWrites
        );
        assert_eq!(
            posture.effective_sandbox_mode,
            LocalSandboxMode::OsSandboxed
        );
        assert!(!posture.local_execution_allowed);
        assert!(!posture.local_mcp_allowed);
        assert!(posture.server_url_locked);
        assert!(posture.auto_update_disabled);

        // Server URL lock prevents switching/upserting and forces MDM HTTPS origin.
        assert_eq!(
            mdm.effective_server_url(active).unwrap(),
            "https://locked.corp.example"
        );
        let alt = ServerProfile::new("Personal", "https://personal.example.com", false).unwrap();
        assert_eq!(
            cfg.upsert_profile(alt, &mdm),
            Err(ConfigError::ServerUrlLockedByMdm)
        );
        assert_eq!(
            cfg.switch_active_profile("default", &mdm),
            Err(ConfigError::ServerUrlLockedByMdm)
        );

        // MinAppVersion enforcement rejects older installed versions and allows >= required.
        let non_compliant = evaluate_min_app_version(&mdm, "0.1.0").unwrap();
        assert!(!non_compliant.compliant);
        assert_eq!(non_compliant.min_required_version.as_deref(), Some("0.2.0"));
        assert!(matches!(
            require_min_app_version(&mdm, "0.1.0"),
            Err(ConfigError::BelowMinimumVersion { .. })
        ));
        assert!(require_min_app_version(&mdm, "0.2.0").unwrap().compliant);
        assert!(require_min_app_version(&mdm, "0.3.1").unwrap().compliant);
        // Prerelease of required version is strictly less than final release per SemVer.
        assert!(
            !evaluate_min_app_version(&mdm, "0.2.0-rc.1")
                .unwrap()
                .compliant
        );

        // Status payload surfaces governance state cleanly.
        let status = build_mdm_policy_status(
            &mdm,
            &MdmPolicySource::WindowsRegistry(WINDOWS_MDM_REGISTRY_KEY.to_string()),
            cfg.active_profile().unwrap(),
            "0.1.0",
        )
        .unwrap();
        assert!(status.managed);
        assert!(status.server_url_locked);
        assert!(!status.min_version_status.compliant);
        assert_eq!(status.auto_update_channel, Some(UpdateChannel::Enterprise));
    }

    #[test]
    fn system_mdm_loader_reads_plist_and_json_overrides_and_fails_closed_on_corrupt_file() {
        let dir = TempDir::new().unwrap();

        let plist_path = dir.path().join("managed.plist");
        fs::write(
            &plist_path,
            br#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
    <key>ServerUrl</key>
    <string>https://mdm-plist.corp.example</string>
    <key>MinAppVersion</key>
    <string>0.1.0</string>
</dict>
</plist>"#,
        )
        .unwrap();

        let loader = SystemMdmPolicyLoader::with_options(
            Some(plist_path.clone()),
            dir.path().join("absent.plist"),
            false,
        );
        let loaded = loader.load_with_source().unwrap();
        assert!(loaded.active);
        assert_eq!(loaded.source, MdmPolicySource::EnvPolicyFile(plist_path));
        assert_eq!(
            loaded.policy.server_url.as_deref(),
            Some("https://mdm-plist.corp.example")
        );

        // Corrupt override file must fail closed rather than falling back to unrestricted policy.
        let corrupt = dir.path().join("corrupt.json");
        fs::write(&corrupt, r#"{"NotAValidKey": true}"#).unwrap();
        let corrupt_loader = SystemMdmPolicyLoader::with_options(
            Some(corrupt),
            dir.path().join("absent.plist"),
            false,
        );
        assert!(corrupt_loader.load_with_source().is_err());

        // Absent override + disabled OS store yields unrestricted inactive policy.
        let empty_loader =
            SystemMdmPolicyLoader::with_options(None, dir.path().join("absent.plist"), false);
        let empty = empty_loader.load_with_source().unwrap();
        assert!(!empty.active);
        assert_eq!(empty.source, MdmPolicySource::None);
    }

    #[cfg(target_os = "windows")]
    #[test]
    fn windows_registry_missing_subkey_returns_none_gracefully() {
        use windows_sys::Win32::System::Registry::HKEY_LOCAL_MACHINE;
        let result = windows_registry::read_registry_values(
            HKEY_LOCAL_MACHINE,
            r"Software\Policies\LumenCopilot\NonExistentTestSubkey_1123",
        )
        .expect("missing key should not error");
        assert!(result.is_none());
    }
}
