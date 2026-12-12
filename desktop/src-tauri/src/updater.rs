//! Cryptographically verified Ed25519 desktop auto-updater, manifest validator,
//! downgrade protection, HTTPS endpoint pinning, and enterprise MDM compliance
//! (ADR-0045 §9, Issue #1123 AC-2 & AC-N).
//!
//! Security invariants enforced fail-closed:
//! 1. **Ed25519 verification before trust:** Every update manifest (`latest.json`) and
//!    platform installer payload is verified with `ed25519-dalek` strict verification before
//!    any version metadata or download URL is acted upon.
//! 2. **SemVer downgrade prevention:** Validly signed manifests with `candidate < current`
//!    are rejected (`DowngradeRejected`) to block rollback attacks.
//! 3. **HTTPS-only & pinned hosts:** Both the manifest endpoint and platform artifact URLs
//!    must use `https://` on a pinned release host (or the IT MDM-configured HTTPS mirror);
//!    HTTP redirects are blocked at the transport layer.
//! 4. **Enterprise MDM compliance:** `DisableAutoUpdate = true` halts all update checks
//!    with zero network traffic; `AutoUpdateChannel` pins the release channel so users
//!    cannot opt into prereleases on managed endpoints.

use std::collections::BTreeMap;
use std::time::Duration;

use base64::engine::general_purpose::STANDARD as BASE64_STANDARD;
use base64::Engine;
use ed25519_dalek::{Signature, Signer, SigningKey, VerifyingKey};
use reqwest::redirect::Policy as RedirectPolicy;
use semver::Version;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use thiserror::Error;
use url::{Host, Url};

use crate::config::{MdmPolicy, UpdateChannel};

/// Current compiled desktop application version.
pub const CURRENT_APP_VERSION: &str = env!("CARGO_PKG_VERSION");

/// Default pinned HTTPS endpoint for signed Tauri v2 desktop update manifests.
pub const DEFAULT_UPDATE_ENDPOINT: &str =
    "https://github.com/k-sandhu/lumen-copilot/releases/latest/download/latest.json";

/// Optional environment variable allowing deployment/test override of the Ed25519 public key.
pub const UPDATER_PUBKEY_ENV_VAR: &str = "LUMEN_DESKTOP_UPDATER_PUBKEY";

/// Detached signature header supported alongside `<endpoint>.sig` sidecar files.
pub const SIGNATURE_HEADER_NAME: &str = "x-lumen-signature";

/// Pinned HTTPS hosts permitted for GitHub Releases update manifests and installer downloads.
pub const DEFAULT_PINNED_UPDATE_HOSTS: &[&str] = &[
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "releases.lumencopilot.ai",
];

const PLACEHOLDER_PUBKEY_MARKER: &str = "REPLACE_WITH_";
const MAX_MANIFEST_BYTES: usize = 512 * 1024;
const MAX_SIGNATURE_BYTES: usize = 4 * 1024;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum UpdaterError {
    #[error("auto-updates are disabled by enterprise MDM policy")]
    DisabledByMdm,
    #[error("updater public key is not configured or uses an uninitialized placeholder")]
    UnconfiguredPublicKey,
    #[error("invalid Ed25519 public key: {0}")]
    InvalidPublicKey(String),
    #[error("invalid Ed25519 signature encoding: {0}")]
    InvalidSignature(String),
    #[error("Ed25519 signature verification failed")]
    SignatureVerificationFailed,
    #[error("invalid update manifest JSON: {0}")]
    InvalidManifest(String),
    #[error("invalid semantic version '{0}'")]
    InvalidVersion(String),
    #[error("update downgrade rejected: candidate {candidate} is older than installed {current}")]
    DowngradeRejected { current: String, candidate: String },
    #[error("prerelease update '{version}' is not permitted on '{channel}' channel")]
    PrereleaseRejectedForChannel { version: String, channel: String },
    #[error("manifest channel '{manifest_channel}' is not permitted on effective channel '{effective_channel}'")]
    ChannelMismatch {
        manifest_channel: String,
        effective_channel: String,
    },
    #[error("insecure update URL rejected (HTTPS required): {0}")]
    InsecureUpdateUrl(String),
    #[error("unpinned update host rejected: '{0}'")]
    UnpinnedUpdateHost(String),
    #[error("no signed update artifact available for platform '{0}'")]
    PlatformNotFound(String),
    #[error("invalid SHA-256 digest in update manifest: {0}")]
    InvalidSha256(String),
    #[error("artifact SHA-256 digest mismatch (expected {expected}, got {actual})")]
    Sha256Mismatch { expected: String, actual: String },
    #[error("update transport error: {0}")]
    Transport(String),
}

/// Signed per-platform installer entry inside `UpdateManifest` (Tauri v2 compatible).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlatformArtifact {
    /// Detached Ed25519 signature over the platform installer binary/archive.
    pub signature: String,
    /// HTTPS-only download URL hosted on a pinned release origin.
    pub url: String,
    /// Optional SHA-256 hex digest of the installer archive for defense-in-depth verification.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sha256: Option<String>,
}

/// Signed desktop update manifest (`latest.json`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UpdateManifest {
    pub version: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub notes: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pub_date: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub channel: Option<UpdateChannel>,
    pub platforms: BTreeMap<String, PlatformArtifact>,
}

/// Verified update decision produced after Ed25519, SemVer, channel, and URL validation.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct VerifiedUpdate {
    pub update_available: bool,
    pub current_version: String,
    pub target_version: String,
    pub effective_channel: UpdateChannel,
    pub platform: String,
    pub download_url: Option<String>,
    pub artifact_sha256: Option<String>,
    pub notes: Option<String>,
    pub pub_date: Option<String>,
    pub signature_verified: bool,
}

/// High-level IPC response returned by `check_desktop_update`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum UpdateCheckOutcome {
    DisabledByMdm {
        current_version: String,
        effective_channel: UpdateChannel,
        reason: String,
    },
    UpToDate {
        current_version: String,
        latest_version: String,
        effective_channel: UpdateChannel,
        endpoint_url: String,
    },
    UpdateAvailable {
        update: VerifiedUpdate,
        endpoint_url: String,
    },
}

/// Input payload for the `check_desktop_update` Tauri IPC command.
#[derive(Debug, Clone, Default, Deserialize)]
pub struct CheckUpdateInput {
    #[serde(default)]
    pub channel: Option<UpdateChannel>,
}

/// Resolves the effective update channel, guaranteeing enterprise MDM pinning wins over user choice.
pub fn resolve_effective_channel(
    user_requested: Option<UpdateChannel>,
    mdm: &MdmPolicy,
) -> UpdateChannel {
    mdm.auto_update_channel
        .or(user_requested)
        .unwrap_or(UpdateChannel::Stable)
}

/// Resolves the pinned manifest endpoint URL and permitted HTTPS host allowlist for this device.
pub fn resolve_update_endpoint_and_hosts(
    mdm: &MdmPolicy,
) -> Result<(Url, Vec<String>), UpdaterError> {
    let raw_endpoint = mdm
        .update_endpoint_url
        .as_deref()
        .unwrap_or(DEFAULT_UPDATE_ENDPOINT);

    let mut allowed_hosts: Vec<String> = DEFAULT_PINNED_UPDATE_HOSTS
        .iter()
        .map(|h| (*h).to_string())
        .collect();

    if let Some(ref mdm_endpoint) = mdm.update_endpoint_url {
        let parsed_mdm = validate_https_url(mdm_endpoint)?;
        if let Some(host) = normalized_host(&parsed_mdm) {
            if !allowed_hosts.contains(&host) {
                allowed_hosts.push(host);
            }
        }
    }

    let endpoint = validate_pinned_https_url(raw_endpoint, &allowed_hosts)?;
    Ok((endpoint, allowed_hosts))
}

/// Returns the Tauri v2 platform target key for the current operating system and architecture.
pub const fn current_target_platform() -> &'static str {
    #[cfg(all(target_os = "windows", target_arch = "x86_64"))]
    {
        "windows-x86_64"
    }
    #[cfg(all(target_os = "windows", target_arch = "aarch64"))]
    {
        "windows-aarch64"
    }
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    {
        "darwin-aarch64"
    }
    #[cfg(all(target_os = "macos", target_arch = "x86_64"))]
    {
        "darwin-x86_64"
    }
    #[cfg(not(any(
        all(target_os = "windows", target_arch = "x86_64"),
        all(target_os = "windows", target_arch = "aarch64"),
        all(target_os = "macos", target_arch = "aarch64"),
        all(target_os = "macos", target_arch = "x86_64"),
    )))]
    {
        "unsupported"
    }
}

/// Reads the configured Ed25519 updater public key from `LUMEN_DESKTOP_UPDATER_PUBKEY` or
/// `tauri.conf.json` (`plugins.updater.pubkey`).
pub fn configured_updater_public_key() -> Result<String, UpdaterError> {
    if let Ok(env_key) = std::env::var(UPDATER_PUBKEY_ENV_VAR) {
        if !env_key.trim().is_empty() {
            return Ok(env_key);
        }
    }
    let conf: serde_json::Value = serde_json::from_str(include_str!("../tauri.conf.json"))
        .map_err(|e| UpdaterError::InvalidPublicKey(e.to_string()))?;
    let pubkey = conf
        .pointer("/plugins/updater/pubkey")
        .and_then(|v| v.as_str())
        .unwrap_or_default()
        .trim();
    if pubkey.is_empty() || pubkey.contains(PLACEHOLDER_PUBKEY_MARKER) {
        return Err(UpdaterError::UnconfiguredPublicKey);
    }
    Ok(pubkey.to_string())
}

/// Parses an Ed25519 public key from:
/// 1. Raw 32-byte key encoded in standard Base64 or Hex (64 hex chars), OR
/// 2. Tauri / Minisign public key (either full base64-encoded minisign file or direct `RW...` line).
///
/// Always fails closed on placeholder markers, empty strings, invalid lengths, or invalid curve points.
pub fn parse_ed25519_public_key(raw: &str) -> Result<VerifyingKey, UpdaterError> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed.contains(PLACEHOLDER_PUBKEY_MARKER) {
        return Err(UpdaterError::UnconfiguredPublicKey);
    }

    // 1. Hex-encoded raw 32-byte Ed25519 public key (64 hex chars).
    if trimmed.len() == 64 && trimmed.bytes().all(|b| b.is_ascii_hexdigit()) {
        let bytes = hex::decode(trimmed)
            .map_err(|e| UpdaterError::InvalidPublicKey(format!("invalid hex key: {e}")))?;
        return verifying_key_from_slice(&bytes);
    }

    // 2. Direct base64 decode: either raw 32-byte Ed25519 key, 42-byte minisign pubkey,
    // or base64-wrapped multi-line Tauri minisign public key text (`untrusted comment: ...\nRW...`).
    if let Ok(decoded) = BASE64_STANDARD.decode(trimmed) {
        if decoded.len() == 32 {
            return verifying_key_from_slice(&decoded);
        }
        if decoded.len() == 42 && &decoded[0..2] == b"Ed" {
            return verifying_key_from_slice(&decoded[10..42]);
        }
        if let Ok(as_text) = std::str::from_utf8(&decoded) {
            if let Some(key_line) = extract_minisign_payload_line(as_text) {
                let inner = BASE64_STANDARD.decode(key_line).map_err(|e| {
                    UpdaterError::InvalidPublicKey(format!("invalid minisign inner base64: {e}"))
                })?;
                if inner.len() == 42 && &inner[0..2] == b"Ed" {
                    return verifying_key_from_slice(&inner[10..42]);
                }
            }
        }
    }

    // 3. Raw multi-line minisign public key text (`untrusted comment: ...\nRW...`).
    if let Some(key_line) = extract_minisign_payload_line(trimmed) {
        let inner = BASE64_STANDARD.decode(key_line).map_err(|e| {
            UpdaterError::InvalidPublicKey(format!("invalid minisign base64 line: {e}"))
        })?;
        if inner.len() == 42 && &inner[0..2] == b"Ed" {
            return verifying_key_from_slice(&inner[10..42]);
        }
    }

    Err(UpdaterError::InvalidPublicKey(
        "expected 32-byte Ed25519 key (base64/hex) or Tauri minisign Ed25519 public key"
            .to_string(),
    ))
}

fn verifying_key_from_slice(bytes: &[u8]) -> Result<VerifyingKey, UpdaterError> {
    let arr: [u8; 32] = bytes.try_into().map_err(|_| {
        UpdaterError::InvalidPublicKey(format!("expected 32 bytes, got {}", bytes.len()))
    })?;
    VerifyingKey::from_bytes(&arr)
        .map_err(|e| UpdaterError::InvalidPublicKey(format!("invalid Ed25519 curve point: {e}")))
}

fn extract_minisign_payload_line(text: &str) -> Option<&str> {
    let lines: Vec<&str> = text
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .collect();
    if lines.len() >= 2 && lines[0].starts_with("untrusted comment:") {
        Some(lines[1])
    } else {
        None
    }
}

/// Parses an Ed25519 signature from raw 64-byte Base64/Hex or a raw-Ed25519 (`Ed`) minisign blob.
pub fn parse_ed25519_signature(raw: &str) -> Result<Signature, UpdaterError> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(UpdaterError::InvalidSignature(
            "signature must not be empty".to_string(),
        ));
    }

    // 1. Hex-encoded 64-byte signature (128 hex chars).
    if trimmed.len() == 128 && trimmed.bytes().all(|b| b.is_ascii_hexdigit()) {
        let bytes = hex::decode(trimmed)
            .map_err(|e| UpdaterError::InvalidSignature(format!("invalid hex signature: {e}")))?;
        return signature_from_slice(&bytes);
    }

    // 2. Base64-encoded 64-byte raw Ed25519 signature, 74-byte minisign `Ed` struct, or
    // base64-wrapped minisign `.sig` text.
    if let Ok(decoded) = BASE64_STANDARD.decode(trimmed) {
        if decoded.len() == 64 {
            return signature_from_slice(&decoded);
        }
        if decoded.len() == 74 && &decoded[0..2] == b"Ed" {
            return signature_from_slice(&decoded[10..74]);
        }
        if let Ok(as_text) = std::str::from_utf8(&decoded) {
            if let Some(sig_line) = extract_minisign_payload_line(as_text) {
                let inner = BASE64_STANDARD.decode(sig_line).map_err(|e| {
                    UpdaterError::InvalidSignature(format!("invalid minisign sig base64: {e}"))
                })?;
                if inner.len() == 74 && &inner[0..2] == b"Ed" {
                    return signature_from_slice(&inner[10..74]);
                }
            }
        }
    }

    // 3. Raw multi-line minisign signature text.
    if let Some(sig_line) = extract_minisign_payload_line(trimmed) {
        let inner = BASE64_STANDARD.decode(sig_line).map_err(|e| {
            UpdaterError::InvalidSignature(format!("invalid minisign sig base64 line: {e}"))
        })?;
        if inner.len() == 74 && &inner[0..2] == b"Ed" {
            return signature_from_slice(&inner[10..74]);
        }
    }

    Err(UpdaterError::InvalidSignature(
        "expected 64-byte Ed25519 signature (base64/hex) or Ed minisign signature".to_string(),
    ))
}

fn signature_from_slice(bytes: &[u8]) -> Result<Signature, UpdaterError> {
    let arr: [u8; 64] = bytes.try_into().map_err(|_| {
        UpdaterError::InvalidSignature(format!("expected 64 bytes, got {}", bytes.len()))
    })?;
    Ok(Signature::from_bytes(&arr))
}

/// Cryptographically verifies a detached Ed25519 signature over `manifest_bytes` using
/// strict non-malleable verification (`VerifyingKey::verify_strict`).
pub fn verify_update_manifest_signature(
    manifest_bytes: &[u8],
    signature: &str,
    public_key: &str,
) -> Result<(), UpdaterError> {
    if manifest_bytes.is_empty() {
        return Err(UpdaterError::InvalidManifest(
            "update manifest payload is empty".to_string(),
        ));
    }
    let verifying_key = parse_ed25519_public_key(public_key)?;
    let sig = parse_ed25519_signature(signature)?;
    verifying_key
        .verify_strict(manifest_bytes, &sig)
        .map_err(|_| UpdaterError::SignatureVerificationFailed)
}

/// Signs raw payload bytes with an Ed25519 `SigningKey` and encodes the 64-byte signature as Base64.
pub fn sign_update_bytes(payload: &[u8], signing_key: &SigningKey) -> String {
    let sig = signing_key.sign(payload);
    BASE64_STANDARD.encode(sig.to_bytes())
}

/// Encodes a `VerifyingKey` as standard Base64 (32-byte raw Ed25519 key).
pub fn encode_verifying_key_base64(key: &VerifyingKey) -> String {
    BASE64_STANDARD.encode(key.to_bytes())
}

/// Encodes a `VerifyingKey` into the Tauri/minisign base64 public key format.
pub fn encode_minisign_public_key(key: &VerifyingKey, key_id: [u8; 8]) -> String {
    let mut raw = Vec::with_capacity(42);
    raw.extend_from_slice(b"Ed");
    raw.extend_from_slice(&key_id);
    raw.extend_from_slice(key.as_bytes());
    let line = BASE64_STANDARD.encode(raw);
    let doc = format!("untrusted comment: lumen-copilot-desktop updater key\n{line}\n");
    BASE64_STANDARD.encode(doc.as_bytes())
}

/// Validates that `raw` is a strict `https://` URL with no embedded credentials or fragment.
/// Plaintext HTTP is NEVER allowed for updater endpoints or installer downloads (even localhost).
pub fn validate_https_url(raw: &str) -> Result<Url, UpdaterError> {
    let trimmed = raw.trim();
    let parsed = Url::parse(trimmed)
        .map_err(|e| UpdaterError::InsecureUpdateUrl(format!("invalid URL '{trimmed}': {e}")))?;
    if parsed.scheme() != "https" {
        return Err(UpdaterError::InsecureUpdateUrl(format!(
            "scheme '{}' is forbidden; only https:// is allowed",
            parsed.scheme()
        )));
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(UpdaterError::InsecureUpdateUrl(
            "embedded URL credentials are forbidden".to_string(),
        ));
    }
    if parsed.fragment().is_some() {
        return Err(UpdaterError::InsecureUpdateUrl(
            "URL fragments are forbidden".to_string(),
        ));
    }
    if parsed.host().is_none() {
        return Err(UpdaterError::InsecureUpdateUrl(
            "URL is missing a host".to_string(),
        ));
    }
    Ok(parsed)
}

fn normalized_host(url: &Url) -> Option<String> {
    url.host().map(|h| match h {
        Host::Domain(d) => d.to_ascii_lowercase(),
        Host::Ipv4(ip) => ip.to_string(),
        Host::Ipv6(ip) => format!("[{ip}]"),
    })
}

/// Validates that `raw` is HTTPS-only AND its host matches one of `allowed_hosts`.
pub fn validate_pinned_https_url(raw: &str, allowed_hosts: &[String]) -> Result<Url, UpdaterError> {
    let parsed = validate_https_url(raw)?;
    let host = normalized_host(&parsed)
        .ok_or_else(|| UpdaterError::InsecureUpdateUrl("missing host".to_string()))?;
    let pinned = allowed_hosts
        .iter()
        .any(|allowed| allowed.eq_ignore_ascii_case(&host));
    if !pinned {
        return Err(UpdaterError::UnpinnedUpdateHost(host));
    }
    Ok(parsed)
}

/// Verifies a signed update manifest end-to-end (Ed25519 signature, strict schema, SemVer
/// downgrade prevention, MDM channel compliance, and pinned HTTPS platform artifact URL).
pub fn validate_update_manifest(
    manifest_bytes: &[u8],
    signature: &str,
    public_key: &str,
    current_version: &str,
    effective_channel: UpdateChannel,
    target_platform: &str,
    allowed_download_hosts: &[String],
) -> Result<VerifiedUpdate, UpdaterError> {
    // 1. Cryptographically verify raw bytes BEFORE parsing or trusting any field.
    verify_update_manifest_signature(manifest_bytes, signature, public_key)?;

    // 2. Strictly deserialize manifest (`deny_unknown_fields`).
    let manifest: UpdateManifest = serde_json::from_slice(manifest_bytes)
        .map_err(|e| UpdaterError::InvalidManifest(e.to_string()))?;

    // 3. Parse versions strictly and reject downgrades even on validly signed manifests.
    let current = Version::parse(current_version.trim())
        .map_err(|_| UpdaterError::InvalidVersion(current_version.to_string()))?;
    let candidate = Version::parse(manifest.version.trim())
        .map_err(|_| UpdaterError::InvalidVersion(manifest.version.clone()))?;

    if candidate < current {
        return Err(UpdaterError::DowngradeRejected {
            current: current.to_string(),
            candidate: candidate.to_string(),
        });
    }

    // 4. Enforce MDM / effective channel policy before accepting any candidate version.
    enforce_channel_policy(&candidate, manifest.channel, effective_channel)?;

    // If installed version already matches candidate, no update is required.
    if candidate == current {
        return Ok(VerifiedUpdate {
            update_available: false,
            current_version: current.to_string(),
            target_version: candidate.to_string(),
            effective_channel,
            platform: target_platform.to_string(),
            download_url: None,
            artifact_sha256: None,
            notes: manifest.notes,
            pub_date: manifest.pub_date,
            signature_verified: true,
        });
    }

    // 5. Resolve platform artifact (on macOS, allow universal binary fallback).
    let (resolved_platform, artifact) =
        select_platform_artifact(&manifest.platforms, target_platform)?;

    // 6. Validate artifact download URL is strictly HTTPS on a pinned host.
    let verified_url = validate_pinned_https_url(&artifact.url, allowed_download_hosts)?;

    // 7. Validate artifact carries a syntactically valid Ed25519 signature and optional SHA-256.
    parse_ed25519_signature(&artifact.signature)?;
    if let Some(ref digest) = artifact.sha256 {
        validate_sha256_hex(digest)?;
    }

    Ok(VerifiedUpdate {
        update_available: true,
        current_version: current.to_string(),
        target_version: candidate.to_string(),
        effective_channel,
        platform: resolved_platform,
        download_url: Some(verified_url.to_string()),
        artifact_sha256: artifact.sha256.clone(),
        notes: manifest.notes,
        pub_date: manifest.pub_date,
        signature_verified: true,
    })
}

fn enforce_channel_policy(
    candidate: &Version,
    manifest_channel: Option<UpdateChannel>,
    effective_channel: UpdateChannel,
) -> Result<(), UpdaterError> {
    if !candidate.pre.is_empty() && effective_channel != UpdateChannel::Beta {
        return Err(UpdaterError::PrereleaseRejectedForChannel {
            version: candidate.to_string(),
            channel: effective_channel.as_str().to_string(),
        });
    }

    if let Some(m_ch) = manifest_channel {
        let allowed = match effective_channel {
            UpdateChannel::Beta => true,
            UpdateChannel::Stable => m_ch != UpdateChannel::Beta,
            UpdateChannel::Enterprise => m_ch == UpdateChannel::Enterprise,
        };
        if !allowed {
            return Err(UpdaterError::ChannelMismatch {
                manifest_channel: m_ch.as_str().to_string(),
                effective_channel: effective_channel.as_str().to_string(),
            });
        }
    }
    Ok(())
}

fn select_platform_artifact<'a>(
    platforms: &'a BTreeMap<String, PlatformArtifact>,
    target_platform: &str,
) -> Result<(String, &'a PlatformArtifact), UpdaterError> {
    if let Some(artifact) = platforms.get(target_platform) {
        return Ok((target_platform.to_string(), artifact));
    }
    if target_platform.starts_with("darwin-") {
        if let Some(universal) = platforms.get("darwin-universal") {
            return Ok(("darwin-universal".to_string(), universal));
        }
    }
    Err(UpdaterError::PlatformNotFound(target_platform.to_string()))
}

fn validate_sha256_hex(raw: &str) -> Result<String, UpdaterError> {
    let trimmed = raw.trim();
    if trimmed.len() != 64 || !trimmed.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(UpdaterError::InvalidSha256(raw.to_string()));
    }
    Ok(trimmed.to_ascii_lowercase())
}

/// Verifies a downloaded platform installer payload against both its Ed25519 signature and
/// optional SHA-256 digest before installation.
pub fn verify_artifact_payload(
    payload_bytes: &[u8],
    artifact: &PlatformArtifact,
    public_key: &str,
) -> Result<(), UpdaterError> {
    verify_update_manifest_signature(payload_bytes, &artifact.signature, public_key)?;
    if let Some(ref expected_hex) = artifact.sha256 {
        let expected = validate_sha256_hex(expected_hex)?;
        let actual = hex::encode(Sha256::digest(payload_bytes));
        if actual != expected {
            return Err(UpdaterError::Sha256Mismatch { expected, actual });
        }
    }
    Ok(())
}

/// Performs a live HTTPS update check governed by enterprise MDM policy.
///
/// - Immediately returns `UpdateCheckOutcome::DisabledByMdm` (with zero network calls) when
///   `mdm.disable_auto_update == Some(true)`.
/// - Clamps the update channel to `mdm.auto_update_channel` if pinned.
/// - Enforces HTTPS-only transport and HTTPS-only redirect policy against pinned hosts.
/// - Fetches both the manifest and its detached signature (`X-Lumen-Signature` header or
///   `<endpoint>.sig` sidecar) and verifies them with Ed25519 before returning.
pub async fn check_for_update(
    mdm: &MdmPolicy,
    user_requested_channel: Option<UpdateChannel>,
    current_version: &str,
    target_platform: &str,
    public_key_override: Option<&str>,
) -> Result<UpdateCheckOutcome, UpdaterError> {
    let effective_channel = resolve_effective_channel(user_requested_channel, mdm);

    if mdm.disable_auto_update.unwrap_or(false) {
        return Ok(UpdateCheckOutcome::DisabledByMdm {
            current_version: current_version.to_string(),
            effective_channel,
            reason: "Auto-updates are disabled by enterprise MDM policy (DisableAutoUpdate=true)"
                .to_string(),
        });
    }

    let public_key = match public_key_override {
        Some(key) => key.to_string(),
        None => configured_updater_public_key()?,
    };
    // Fail closed early before any network traffic if key is unconfigured or invalid.
    let _ = parse_ed25519_public_key(&public_key)?;

    let (endpoint, allowed_hosts) = resolve_update_endpoint_and_hosts(mdm)?;
    let allowed_for_redirect = allowed_hosts.clone();

    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(20))
        .https_only(true)
        .redirect(RedirectPolicy::custom(move |attempt| {
            if attempt.previous().len() >= 5 {
                return attempt.error("too many HTTPS redirects");
            }
            let target = attempt.url();
            if target.scheme() != "https" {
                return attempt.error("refused redirect to non-HTTPS URL");
            }
            let host = normalized_host(target).unwrap_or_default();
            if !allowed_for_redirect
                .iter()
                .any(|h| h.eq_ignore_ascii_case(&host))
            {
                return attempt.error("refused redirect to unpinned host");
            }
            attempt.follow()
        }))
        .build()
        .map_err(|e| UpdaterError::Transport(e.to_string()))?;

    let resp = client
        .get(endpoint.clone())
        .header(reqwest::header::ACCEPT, "application/json")
        .send()
        .await
        .map_err(|e| UpdaterError::Transport(e.to_string()))?;

    if !resp.status().is_success() {
        return Err(UpdaterError::Transport(format!(
            "update manifest endpoint returned HTTP {}",
            resp.status().as_u16()
        )));
    }

    let header_sig = resp
        .headers()
        .get(SIGNATURE_HEADER_NAME)
        .and_then(|v| v.to_str().ok())
        .map(str::to_string);

    let manifest_bytes = resp
        .bytes()
        .await
        .map_err(|e| UpdaterError::Transport(e.to_string()))?;
    if manifest_bytes.len() > MAX_MANIFEST_BYTES {
        return Err(UpdaterError::InvalidManifest(format!(
            "manifest exceeds maximum size ({MAX_MANIFEST_BYTES} bytes)"
        )));
    }

    let signature = match header_sig {
        Some(sig) if !sig.trim().is_empty() => sig,
        _ => {
            let sig_url = Url::parse(&format!("{endpoint}.sig"))
                .map_err(|e| UpdaterError::Transport(e.to_string()))?;
            let sig_resp = client
                .get(sig_url)
                .send()
                .await
                .map_err(|e| UpdaterError::Transport(e.to_string()))?;
            if !sig_resp.status().is_success() {
                return Err(UpdaterError::Transport(format!(
                    "detached manifest signature (.sig) returned HTTP {}",
                    sig_resp.status().as_u16()
                )));
            }
            let sig_bytes = sig_resp
                .bytes()
                .await
                .map_err(|e| UpdaterError::Transport(e.to_string()))?;
            if sig_bytes.len() > MAX_SIGNATURE_BYTES {
                return Err(UpdaterError::InvalidSignature(
                    "detached signature file exceeds maximum size".to_string(),
                ));
            }
            String::from_utf8(sig_bytes.to_vec()).map_err(|_| {
                UpdaterError::InvalidSignature("detached signature is not valid UTF-8".to_string())
            })?
        }
    };

    let verified = validate_update_manifest(
        &manifest_bytes,
        &signature,
        &public_key,
        current_version,
        effective_channel,
        target_platform,
        &allowed_hosts,
    )?;

    if verified.update_available {
        Ok(UpdateCheckOutcome::UpdateAvailable {
            update: verified,
            endpoint_url: endpoint.to_string(),
        })
    } else {
        Ok(UpdateCheckOutcome::UpToDate {
            current_version: verified.current_version,
            latest_version: verified.target_version,
            effective_channel,
            endpoint_url: endpoint.to_string(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_signing_key(seed_byte: u8) -> SigningKey {
        SigningKey::from_bytes(&[seed_byte; 32])
    }

    fn pinned_hosts() -> Vec<String> {
        DEFAULT_PINNED_UPDATE_HOSTS
            .iter()
            .map(|h| (*h).to_string())
            .collect()
    }

    fn sample_manifest_bytes(
        version: &str,
        channel: Option<UpdateChannel>,
        artifact_url: &str,
        artifact_key: &SigningKey,
        payload_bytes: &[u8],
    ) -> Vec<u8> {
        let artifact_sig = sign_update_bytes(payload_bytes, artifact_key);
        let artifact_sha = hex::encode(Sha256::digest(payload_bytes));
        let mut platforms = BTreeMap::new();
        platforms.insert(
            "windows-x86_64".to_string(),
            PlatformArtifact {
                signature: artifact_sig.clone(),
                url: artifact_url.to_string(),
                sha256: Some(artifact_sha.clone()),
            },
        );
        platforms.insert(
            "darwin-universal".to_string(),
            PlatformArtifact {
                signature: artifact_sig,
                url: artifact_url.to_string(),
                sha256: Some(artifact_sha),
            },
        );
        let manifest = UpdateManifest {
            version: version.to_string(),
            notes: Some("Security fixes and MDM improvements".to_string()),
            pub_date: Some("2026-12-12T20:00:00Z".to_string()),
            channel,
            platforms,
        };
        serde_json::to_vec(&manifest).unwrap()
    }

    #[test]
    fn valid_ed25519_signature_verifies_for_raw_base64_hex_and_minisign_keys() {
        let key = test_signing_key(0x42);
        let payload = b"signed-installer-archive-bytes";
        let manifest_bytes = sample_manifest_bytes(
            "0.2.0",
            Some(UpdateChannel::Stable),
            "https://github.com/k-sandhu/lumen-copilot/releases/download/desktop-v0.2.0/LumenCopilot_0.2.0_x64.msi.zip",
            &key,
            payload,
        );
        let sig_b64 = sign_update_bytes(&manifest_bytes, &key);
        let pub_b64 = encode_verifying_key_base64(&key.verifying_key());
        let pub_hex = hex::encode(key.verifying_key().to_bytes());
        let pub_minisign =
            encode_minisign_public_key(&key.verifying_key(), [1, 2, 3, 4, 5, 6, 7, 8]);

        assert!(verify_update_manifest_signature(&manifest_bytes, &sig_b64, &pub_b64).is_ok());
        assert!(verify_update_manifest_signature(&manifest_bytes, &sig_b64, &pub_hex).is_ok());
        assert!(verify_update_manifest_signature(&manifest_bytes, &sig_b64, &pub_minisign).is_ok());

        // Full validation succeeds on Windows and macOS universal fallback.
        let verified_win = validate_update_manifest(
            &manifest_bytes,
            &sig_b64,
            &pub_minisign,
            "0.1.0",
            UpdateChannel::Stable,
            "windows-x86_64",
            &pinned_hosts(),
        )
        .expect("valid upgrade manifest");
        assert!(verified_win.update_available);
        assert!(verified_win.signature_verified);
        assert_eq!(verified_win.target_version, "0.2.0");
        assert_eq!(verified_win.platform, "windows-x86_64");

        let verified_mac = validate_update_manifest(
            &manifest_bytes,
            &sig_b64,
            &pub_b64,
            "0.1.0",
            UpdateChannel::Stable,
            "darwin-aarch64",
            &pinned_hosts(),
        )
        .expect("valid macOS universal fallback");
        assert_eq!(verified_mac.platform, "darwin-universal");
    }

    #[test]
    fn tampered_manifest_wrong_key_and_placeholder_key_fail_closed() {
        let legitimate_key = test_signing_key(0x11);
        let attacker_key = test_signing_key(0x99);
        let payload = b"genuine-binary";
        let mut manifest_bytes = sample_manifest_bytes(
            "0.2.0",
            Some(UpdateChannel::Stable),
            "https://github.com/k-sandhu/lumen-copilot/releases/download/desktop-v0.2.0/app.msi",
            &legitimate_key,
            payload,
        );
        let sig = sign_update_bytes(&manifest_bytes, &legitimate_key);
        let pub_key = encode_verifying_key_base64(&legitimate_key.verifying_key());
        let wrong_pub = encode_verifying_key_base64(&attacker_key.verifying_key());

        // Wrong public key fails closed.
        assert_eq!(
            verify_update_manifest_signature(&manifest_bytes, &sig, &wrong_pub),
            Err(UpdaterError::SignatureVerificationFailed)
        );

        // Placeholder or empty public key fails closed.
        assert_eq!(
            verify_update_manifest_signature(
                &manifest_bytes,
                &sig,
                "REPLACE_WITH_ED25519_TAURI_UPDATER_PUBLIC_KEY_IN_RELEASE_CI"
            ),
            Err(UpdaterError::UnconfiguredPublicKey)
        );
        assert_eq!(
            verify_update_manifest_signature(&manifest_bytes, &sig, ""),
            Err(UpdaterError::UnconfiguredPublicKey)
        );

        // Flipping a single byte in the manifest fails closed.
        manifest_bytes[10] ^= 0x01;
        assert_eq!(
            verify_update_manifest_signature(&manifest_bytes, &sig, &pub_key),
            Err(UpdaterError::SignatureVerificationFailed)
        );
    }

    #[test]
    fn downgrade_version_fails_closed_even_when_validly_signed() {
        let key = test_signing_key(0x33);
        let manifest_bytes = sample_manifest_bytes(
            "0.1.9",
            Some(UpdateChannel::Stable),
            "https://github.com/k-sandhu/lumen-copilot/releases/download/desktop-v0.1.9/app.msi",
            &key,
            b"older-installer",
        );
        let sig = sign_update_bytes(&manifest_bytes, &key);
        let pub_key = encode_verifying_key_base64(&key.verifying_key());

        let err = validate_update_manifest(
            &manifest_bytes,
            &sig,
            &pub_key,
            "0.2.0",
            UpdateChannel::Stable,
            "windows-x86_64",
            &pinned_hosts(),
        )
        .unwrap_err();
        assert_eq!(
            err,
            UpdaterError::DowngradeRejected {
                current: "0.2.0".to_string(),
                candidate: "0.1.9".to_string(),
            }
        );

        // Equal version reports up-to-date (update_available = false).
        let same = validate_update_manifest(
            &manifest_bytes,
            &sig,
            &pub_key,
            "0.1.9",
            UpdateChannel::Stable,
            "windows-x86_64",
            &pinned_hosts(),
        )
        .expect("equal version is up-to-date");
        assert!(!same.update_available);
    }

    #[test]
    fn non_https_and_unpinned_update_urls_fail_closed() {
        let key = test_signing_key(0x55);
        let pub_key = encode_verifying_key_base64(&key.verifying_key());

        // Endpoint validation rejects http:// (even localhost), file://, credentials, and unpinned hosts.
        assert!(matches!(
            validate_pinned_https_url(
                "http://github.com/k-sandhu/lumen-copilot/releases/latest/download/latest.json",
                &pinned_hosts()
            ),
            Err(UpdaterError::InsecureUpdateUrl(_))
        ));
        assert!(matches!(
            validate_pinned_https_url("http://localhost:8080/latest.json", &pinned_hosts()),
            Err(UpdaterError::InsecureUpdateUrl(_))
        ));
        assert!(matches!(
            validate_pinned_https_url("file:///tmp/latest.json", &pinned_hosts()),
            Err(UpdaterError::InsecureUpdateUrl(_))
        ));
        assert!(matches!(
            validate_pinned_https_url("https://evil.attacker.example/latest.json", &pinned_hosts()),
            Err(UpdaterError::UnpinnedUpdateHost(_))
        ));

        // Even inside a validly signed manifest, an HTTP artifact URL fails closed.
        let http_manifest = sample_manifest_bytes(
            "0.3.0",
            Some(UpdateChannel::Stable),
            "http://github.com/k-sandhu/lumen-copilot/releases/download/desktop-v0.3.0/app.msi",
            &key,
            b"payload",
        );
        let http_sig = sign_update_bytes(&http_manifest, &key);
        assert!(matches!(
            validate_update_manifest(
                &http_manifest,
                &http_sig,
                &pub_key,
                "0.1.0",
                UpdateChannel::Stable,
                "windows-x86_64",
                &pinned_hosts(),
            ),
            Err(UpdaterError::InsecureUpdateUrl(_))
        ));

        // Validly signed manifest pointing to an unpinned HTTPS host also fails closed.
        let unpinned_manifest = sample_manifest_bytes(
            "0.3.0",
            Some(UpdateChannel::Stable),
            "https://untrusted-cdn.example.com/app.msi",
            &key,
            b"payload",
        );
        let unpinned_sig = sign_update_bytes(&unpinned_manifest, &key);
        assert!(matches!(
            validate_update_manifest(
                &unpinned_manifest,
                &unpinned_sig,
                &pub_key,
                "0.1.0",
                UpdateChannel::Stable,
                "windows-x86_64",
                &pinned_hosts(),
            ),
            Err(UpdaterError::UnpinnedUpdateHost(_))
        ));
    }

    #[tokio::test]
    async fn mdm_disable_auto_update_and_channel_pinning_override_user_requests() {
        let mdm_disabled = MdmPolicy {
            disable_auto_update: Some(true),
            auto_update_channel: Some(UpdateChannel::Enterprise),
            ..Default::default()
        };

        // User requests Beta update check, but MDM disables auto-update and pins Enterprise.
        let outcome = check_for_update(
            &mdm_disabled,
            Some(UpdateChannel::Beta),
            "0.1.0",
            "windows-x86_64",
            None,
        )
        .await
        .expect("MDM disabled returns clean DisabledByMdm status without network call");
        match outcome {
            UpdateCheckOutcome::DisabledByMdm {
                current_version,
                effective_channel,
                ..
            } => {
                assert_eq!(current_version, "0.1.0");
                assert_eq!(effective_channel, UpdateChannel::Enterprise);
            }
            other => panic!("expected DisabledByMdm, got {other:?}"),
        }

        // Channel pinning: MDM pins Stable -> user requesting Beta still resolves to Stable,
        // and prerelease or beta-channel manifests are rejected fail-closed.
        let mdm_stable = MdmPolicy {
            auto_update_channel: Some(UpdateChannel::Stable),
            ..Default::default()
        };
        let effective = resolve_effective_channel(Some(UpdateChannel::Beta), &mdm_stable);
        assert_eq!(effective, UpdateChannel::Stable);

        let key = test_signing_key(0x77);
        let pub_key = encode_verifying_key_base64(&key.verifying_key());
        let beta_manifest = sample_manifest_bytes(
            "0.3.0-beta.1",
            Some(UpdateChannel::Beta),
            "https://github.com/k-sandhu/lumen-copilot/releases/download/desktop-v0.3.0-beta.1/app.msi",
            &key,
            b"beta-payload",
        );
        let beta_sig = sign_update_bytes(&beta_manifest, &key);
        assert!(matches!(
            validate_update_manifest(
                &beta_manifest,
                &beta_sig,
                &pub_key,
                "0.1.0",
                effective,
                "windows-x86_64",
                &pinned_hosts(),
            ),
            Err(UpdaterError::PrereleaseRejectedForChannel { .. })
        ));
    }

    #[test]
    fn artifact_payload_verification_checks_both_ed25519_and_sha256() {
        let key = test_signing_key(0xAB);
        let pub_key = encode_verifying_key_base64(&key.verifying_key());
        let genuine_bytes = b"genuine-windows-msi-bytes";
        let artifact = PlatformArtifact {
            signature: sign_update_bytes(genuine_bytes, &key),
            url:
                "https://github.com/k-sandhu/lumen-copilot/releases/download/desktop-v0.2.0/app.msi"
                    .to_string(),
            sha256: Some(hex::encode(Sha256::digest(genuine_bytes))),
        };

        assert!(verify_artifact_payload(genuine_bytes, &artifact, &pub_key).is_ok());

        // Tampered payload fails Ed25519 verification.
        assert_eq!(
            verify_artifact_payload(b"tampered-windows-msi-bytes", &artifact, &pub_key),
            Err(UpdaterError::SignatureVerificationFailed)
        );

        // Validly signed payload with mismatched SHA-256 fails closed.
        let mismatched_sha = PlatformArtifact {
            sha256: Some("0".repeat(64)),
            ..artifact
        };
        assert!(matches!(
            verify_artifact_payload(genuine_bytes, &mismatched_sha, &pub_key),
            Err(UpdaterError::Sha256Mismatch { .. })
        ));
    }
}
