//! OS Keychain (macOS Security.framework) / Windows Credential Manager vault for
//! rotating native desktop refresh tokens (ADR-0045 §3.3).
//!
//! Security invariant: `SecretToken` zeroizes on drop, redacts `Debug`, and deliberately
//! does NOT implement `serde::Serialize` so raw refresh tokens cannot be serialized across
//! Tauri IPC into WebView JS.

use std::collections::HashMap;
use std::fmt;
use std::sync::RwLock;

use sha2::{Digest, Sha256};
use thiserror::Error;
use zeroize::{Zeroize, ZeroizeOnDrop};

/// Keychain / Credential Manager service namespace for Lumen Copilot Desktop.
pub const KEYCHAIN_SERVICE_NAME: &str = "ai.lumencopilot.desktop";

#[derive(Debug, Error, PartialEq, Eq)]
pub enum KeychainError {
    #[error("invalid credential key: {0}")]
    InvalidKey(String),
    #[error("credential token must not be empty")]
    EmptySecret,
    #[error("OS credential store error: {0}")]
    Backend(String),
}

/// Deterministic credential key scoped by `(sha256(normalized_server_origin), device_id)`
/// per ADR-0045 §3.3 so multiple remote Lumen environments never collide.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct CredentialKey {
    account_name: String,
    origin_sha256: String,
    device_id: String,
}

impl CredentialKey {
    pub fn new(server_origin: &str, device_id: &str) -> Result<Self, KeychainError> {
        let normalized_origin = server_origin
            .trim()
            .trim_end_matches('/')
            .to_ascii_lowercase();
        let trimmed_device = device_id.trim();
        if normalized_origin.is_empty() {
            return Err(KeychainError::InvalidKey(
                "server origin must not be empty".to_string(),
            ));
        }
        if trimmed_device.is_empty() {
            return Err(KeychainError::InvalidKey(
                "device_id must not be empty".to_string(),
            ));
        }
        let digest = Sha256::digest(normalized_origin.as_bytes());
        let origin_sha256 = hex::encode(digest);
        let account_name = format!("refresh:{origin_sha256}:{trimmed_device}");
        Ok(Self {
            account_name,
            origin_sha256,
            device_id: trimmed_device.to_string(),
        })
    }

    pub fn account_name(&self) -> &str {
        &self.account_name
    }

    pub fn origin_sha256(&self) -> &str {
        &self.origin_sha256
    }

    pub fn device_id(&self) -> &str {
        &self.device_id
    }
}

/// Memory-zeroized secret wrapper for refresh tokens.
///
/// Intentionally omits `serde::Serialize` so refresh tokens stay strictly inside Rust.
#[derive(Clone, PartialEq, Eq, Zeroize, ZeroizeOnDrop)]
pub struct SecretToken(String);

impl SecretToken {
    pub fn new(raw: impl Into<String>) -> Result<Self, KeychainError> {
        let s = raw.into();
        if s.trim().is_empty() {
            return Err(KeychainError::EmptySecret);
        }
        Ok(Self(s))
    }

    /// Exposes the raw token strictly to internal Rust callers (keychain & HTTP/WS proxy).
    pub(crate) fn expose(&self) -> &str {
        &self.0
    }
}

impl fmt::Debug for SecretToken {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("SecretToken([REDACTED])")
    }
}

/// Storage abstraction implemented by the OS Keychain / Credential Manager and an
/// in-memory double for headless unit tests.
pub trait CredentialStore: Send + Sync {
    fn store_refresh_token(
        &self,
        key: &CredentialKey,
        token: &SecretToken,
    ) -> Result<(), KeychainError>;

    fn load_refresh_token(&self, key: &CredentialKey)
        -> Result<Option<SecretToken>, KeychainError>;

    fn delete_refresh_token(&self, key: &CredentialKey) -> Result<(), KeychainError>;
}

/// Production credential store backed by macOS Keychain (`Security.framework`) and
/// Windows Credential Manager (`CredWriteW`) via the `keyring` crate.
#[derive(Debug, Clone)]
pub struct OsKeychainStore {
    service_name: String,
}

impl Default for OsKeychainStore {
    fn default() -> Self {
        Self::new(KEYCHAIN_SERVICE_NAME)
    }
}

impl OsKeychainStore {
    pub fn new(service_name: impl Into<String>) -> Self {
        Self {
            service_name: service_name.into(),
        }
    }

    fn entry(&self, key: &CredentialKey) -> Result<keyring::Entry, KeychainError> {
        keyring::Entry::new(&self.service_name, key.account_name())
            .map_err(|e| KeychainError::Backend(e.to_string()))
    }
}

impl CredentialStore for OsKeychainStore {
    fn store_refresh_token(
        &self,
        key: &CredentialKey,
        token: &SecretToken,
    ) -> Result<(), KeychainError> {
        let entry = self.entry(key)?;
        entry
            .set_password(token.expose())
            .map_err(|e| KeychainError::Backend(e.to_string()))
    }

    fn load_refresh_token(
        &self,
        key: &CredentialKey,
    ) -> Result<Option<SecretToken>, KeychainError> {
        let entry = self.entry(key)?;
        match entry.get_password() {
            Ok(secret) => Ok(Some(SecretToken::new(secret)?)),
            Err(keyring::Error::NoEntry) => Ok(None),
            Err(err) => Err(KeychainError::Backend(err.to_string())),
        }
    }

    fn delete_refresh_token(&self, key: &CredentialKey) -> Result<(), KeychainError> {
        let entry = self.entry(key)?;
        match entry.delete_credential() {
            Ok(()) | Err(keyring::Error::NoEntry) => Ok(()),
            Err(err) => Err(KeychainError::Backend(err.to_string())),
        }
    }
}

/// Thread-safe in-memory credential store for headless unit tests and offline CI.
#[derive(Debug, Default)]
pub struct InMemoryCredentialStore {
    entries: RwLock<HashMap<String, SecretToken>>,
}

impl InMemoryCredentialStore {
    pub fn new() -> Self {
        Self::default()
    }
}

impl CredentialStore for InMemoryCredentialStore {
    fn store_refresh_token(
        &self,
        key: &CredentialKey,
        token: &SecretToken,
    ) -> Result<(), KeychainError> {
        let mut guard = self
            .entries
            .write()
            .map_err(|_| KeychainError::Backend("memory store lock poisoned".to_string()))?;
        guard.insert(key.account_name().to_string(), token.clone());
        Ok(())
    }

    fn load_refresh_token(
        &self,
        key: &CredentialKey,
    ) -> Result<Option<SecretToken>, KeychainError> {
        let guard = self
            .entries
            .read()
            .map_err(|_| KeychainError::Backend("memory store lock poisoned".to_string()))?;
        Ok(guard.get(key.account_name()).cloned())
    }

    fn delete_refresh_token(&self, key: &CredentialKey) -> Result<(), KeychainError> {
        let mut guard = self
            .entries
            .write()
            .map_err(|_| KeychainError::Backend("memory store lock poisoned".to_string()))?;
        guard.remove(key.account_name());
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn credential_key_scopes_by_origin_sha256_and_device_id() {
        let k1 = CredentialKey::new("https://Lumen.Corp.Example/", "dev-1").unwrap();
        let k2 = CredentialKey::new("https://lumen.corp.example", "dev-1").unwrap();
        let k3 = CredentialKey::new("https://staging.corp.example", "dev-1").unwrap();
        let k4 = CredentialKey::new("https://lumen.corp.example", "dev-2").unwrap();

        assert_eq!(k1, k2);
        assert_ne!(k1, k3);
        assert_ne!(k1, k4);
        assert_eq!(k1.origin_sha256().len(), 64);
        assert!(k1.account_name().starts_with("refresh:"));
        assert!(CredentialKey::new("", "dev-1").is_err());
        assert!(CredentialKey::new("https://lumen.corp.example", "   ").is_err());
    }

    #[test]
    fn secret_token_redacts_debug_and_rejects_empty() {
        assert_eq!(SecretToken::new("   "), Err(KeychainError::EmptySecret));
        let secret = SecretToken::new("rt_super_secret_value_123").unwrap();
        let debug_str = format!("{secret:?}");
        assert!(!debug_str.contains("rt_super_secret_value_123"));
        assert!(debug_str.contains("REDACTED"));
    }

    #[test]
    fn memory_credential_store_lifecycle_and_rotation() {
        let store = InMemoryCredentialStore::new();
        let key_a = CredentialKey::new("https://a.lumen.example", "dev-1").unwrap();
        let key_b = CredentialKey::new("https://b.lumen.example", "dev-1").unwrap();

        assert_eq!(store.load_refresh_token(&key_a).unwrap(), None);

        let token_v1 = SecretToken::new("rt_v1_abc").unwrap();
        store.store_refresh_token(&key_a, &token_v1).unwrap();
        assert_eq!(
            store.load_refresh_token(&key_a).unwrap().unwrap().expose(),
            "rt_v1_abc"
        );
        // Different environment remains isolated.
        assert_eq!(store.load_refresh_token(&key_b).unwrap(), None);

        // Token rotation replaces previous value atomically.
        let token_v2 = SecretToken::new("rt_v2_def").unwrap();
        store.store_refresh_token(&key_a, &token_v2).unwrap();
        assert_eq!(
            store.load_refresh_token(&key_a).unwrap().unwrap().expose(),
            "rt_v2_def"
        );

        store.delete_refresh_token(&key_a).unwrap();
        assert_eq!(store.load_refresh_token(&key_a).unwrap(), None);
        // Idempotent delete.
        store.delete_refresh_token(&key_a).unwrap();
    }
}
