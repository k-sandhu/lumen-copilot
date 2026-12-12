//! Authenticated HTTPS REST + WSS transport proxy (ADR-0045 §2.2, §3.2–§3.4).
//!
//! All desktop traffic to the remote Lumen Copilot backend flows through this module:
//! - Rotating refresh tokens remain exclusively in `CredentialStore` (`keychain.rs`).
//! - Short-lived access JWTs stay strictly in Rust memory (`Zeroizing<String>`).
//! - HTTP requests inject `Authorization: Bearer <jwt>`, strip `Set-Cookie`, disable
//!   cross-origin redirects, and transparently perform single-flight refresh on `401`.
//! - WebSocket upgrades attach `Authorization: Bearer <jwt>` via HTTP upgrade headers
//!   (never `?access_token=` in URL query strings).

use std::collections::HashMap;
use std::sync::Arc;
use std::time::{Duration, Instant};

use futures_util::StreamExt;
use http::header::{AUTHORIZATION, COOKIE, HOST, SET_COOKIE};
use reqwest::{Client, Method, StatusCode};
use serde::{Deserialize, Serialize};
use thiserror::Error;
use tokio::net::TcpStream;
use tokio::sync::{Mutex, RwLock};
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::HeaderValue;
use tokio_tungstenite::tungstenite::Error as WsError;
use tokio_tungstenite::{connect_async, MaybeTlsStream, WebSocketStream};
use url::Url;
use zeroize::Zeroizing;

use crate::config::{validate_server_url, ConfigError, MdmPolicy, ServerProfile};
use crate::keychain::{CredentialKey, CredentialStore, KeychainError, SecretToken};

/// Native desktop auth endpoints defined in ADR-0045 §3.2.
pub const NATIVE_TOKEN_PATH: &str = "/api/v1/auth/native/token";
pub const NATIVE_REFRESH_PATH: &str = "/api/v1/auth/native/refresh";
pub const NATIVE_LOGOUT_PATH: &str = "/api/v1/auth/native/logout";
pub const HEALTH_PATH: &str = "/health";

/// Proactive refresh skew before access token expiry.
const ACCESS_TOKEN_REFRESH_SKEW: Duration = Duration::from_secs(30);

#[derive(Debug, Error)]
pub enum ProxyError {
    #[error("configuration error: {0}")]
    Config(#[from] ConfigError),
    #[error("keychain error: {0}")]
    Keychain(#[from] KeychainError),
    #[error("invalid request path: {0}")]
    InvalidPath(String),
    #[error("invalid HTTP method: {0}")]
    InvalidMethod(String),
    #[error("authentication required (no valid desktop session)")]
    Unauthenticated,
    #[error("HTTP transport error: {0}")]
    Http(String),
    #[error("WebSocket transport error: {0}")]
    WebSocket(String),
    #[error("backend returned error status {status}: {body}")]
    RemoteAuthError { status: u16, body: String },
}

/// Non-secret summary returned to WebView JS after login/code exchange.
/// Never contains `access_token` or `refresh_token`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AuthSessionSummary {
    pub authenticated: bool,
    pub device_id: String,
    pub server_url: String,
    pub expires_in: u64,
}

/// Typed HTTP request forwarded from WebView JS to the active Lumen backend.
#[derive(Debug, Clone, Deserialize)]
pub struct ProxyHttpRequest {
    pub method: String,
    /// Relative API path on the active server origin (e.g. `/api/v1/chat/sessions`).
    pub path: String,
    #[serde(default)]
    pub headers: HashMap<String, String>,
    #[serde(default)]
    pub body: Option<String>,
}

/// Sanitized HTTP response returned to WebView JS (with `Set-Cookie` stripped).
#[derive(Debug, Clone, Serialize)]
pub struct ProxyHttpResponse {
    pub status: u16,
    pub headers: HashMap<String, String>,
    pub body: String,
}

/// Remote `/health` probe result.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HealthProbeResult {
    pub ok: bool,
    pub status: u16,
    pub server_url: String,
}

#[derive(Debug, Deserialize)]
struct NativeTokenResponse {
    access_token: String,
    #[serde(default = "default_expires_in")]
    expires_in: u64,
    refresh_token: String,
}

const fn default_expires_in() -> u64 {
    900
}

#[derive(Debug, Serialize)]
struct PasswordTokenRequest<'a> {
    grant_type: &'static str,
    email: &'a str,
    password: &'a str,
    device_id: &'a str,
}

#[derive(Debug, Serialize)]
struct AuthCodeTokenRequest<'a> {
    grant_type: &'static str,
    code: &'a str,
    code_verifier: &'a str,
    redirect_uri: &'a str,
    device_id: &'a str,
}

#[derive(Debug, Serialize)]
struct NativeRefreshRequest<'a> {
    refresh_token: &'a str,
    device_id: &'a str,
}

#[derive(Debug, Serialize)]
struct NativeLogoutRequest<'a> {
    #[serde(skip_serializing_if = "Option::is_none")]
    refresh_token: Option<&'a str>,
    device_id: &'a str,
}

#[derive(Clone)]
struct CachedAccessToken {
    token: Zeroizing<String>,
    expires_at: Instant,
}

impl CachedAccessToken {
    fn is_fresh(&self) -> bool {
        Instant::now() + ACCESS_TOKEN_REFRESH_SKEW < self.expires_at
    }
}

pub type DesktopWsStream = WebSocketStream<MaybeTlsStream<TcpStream>>;

/// Authenticated HTTPS & WSS client owned by the Rust host.
pub struct HttpWsProxy {
    client: Client,
    credentials: Arc<dyn CredentialStore>,
    /// Keyed by `CredentialKey::account_name()`.
    access_tokens: RwLock<HashMap<String, CachedAccessToken>>,
    /// Single-flight refresh lock preventing refresh-token replay races across concurrent 401s.
    refresh_lock: Mutex<()>,
}

impl HttpWsProxy {
    pub fn new(credentials: Arc<dyn CredentialStore>) -> Result<Self, ProxyError> {
        let client = Client::builder()
            // Never follow redirects automatically so Bearer headers cannot leak cross-origin.
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_secs(15))
            .timeout(Duration::from_secs(60))
            .user_agent(format!("LumenCopilotDesktop/{}", env!("CARGO_PKG_VERSION")))
            .build()
            .map_err(|e| ProxyError::Http(e.to_string()))?;

        Ok(Self {
            client,
            credentials,
            access_tokens: RwLock::new(HashMap::new()),
            refresh_lock: Mutex::new(()),
        })
    }

    /// Returns true if the active profile currently has an in-memory access token OR a stored
    /// Keychain refresh token (never exposes any secret value).
    pub async fn has_session(&self, server_url: &str, device_id: &str) -> bool {
        let Ok(key) = CredentialKey::new(server_url, device_id) else {
            return false;
        };
        if self
            .access_tokens
            .read()
            .await
            .contains_key(key.account_name())
        {
            return true;
        }
        matches!(self.credentials.load_refresh_token(&key), Ok(Some(_)))
    }

    /// Probes `GET <origin>/health` before persisting a new server profile (ADR-0045 §3.1).
    pub async fn probe_health(
        &self,
        raw_server_url: &str,
        allow_insecure_local_dev: bool,
        mdm_locked: bool,
    ) -> Result<HealthProbeResult, ProxyError> {
        let origin = validate_server_url(raw_server_url, allow_insecure_local_dev, mdm_locked)?;
        let target = format!("{origin}{HEALTH_PATH}");
        let resp = self
            .client
            .get(&target)
            .send()
            .await
            .map_err(|e| ProxyError::Http(e.to_string()))?;
        let status = resp.status();
        Ok(HealthProbeResult {
            ok: status.is_success(),
            status: status.as_u16(),
            server_url: origin,
        })
    }

    /// Authenticates via password grant against `POST /api/v1/auth/native/token`, storing the
    /// rotating refresh token strictly in OS Keychain and caching the access JWT in Rust memory.
    pub async fn login_with_password(
        &self,
        profile: &ServerProfile,
        mdm: &MdmPolicy,
        email: &str,
        password: &str,
    ) -> Result<AuthSessionSummary, ProxyError> {
        let origin = mdm.effective_server_url(profile)?;
        let url = format!("{origin}{NATIVE_TOKEN_PATH}");
        let payload = PasswordTokenRequest {
            grant_type: "password",
            email,
            password,
            device_id: &profile.device_id,
        };
        self.exchange_and_persist_tokens(&origin, &profile.device_id, &url, &payload)
            .await
    }

    /// Exchanges an OAuth2 PKCE (`S256`) authorization code via `POST /api/v1/auth/native/token`.
    pub async fn exchange_authorization_code(
        &self,
        profile: &ServerProfile,
        mdm: &MdmPolicy,
        code: &str,
        code_verifier: &str,
        redirect_uri: &str,
    ) -> Result<AuthSessionSummary, ProxyError> {
        let origin = mdm.effective_server_url(profile)?;
        let url = format!("{origin}{NATIVE_TOKEN_PATH}");
        let payload = AuthCodeTokenRequest {
            grant_type: "authorization_code",
            code,
            code_verifier,
            redirect_uri,
            device_id: &profile.device_id,
        };
        self.exchange_and_persist_tokens(&origin, &profile.device_id, &url, &payload)
            .await
    }

    /// Revokes the active native desktop session (`POST /api/v1/auth/native/logout`), clears
    /// in-memory access JWT, and deletes the OS Keychain refresh token.
    pub async fn logout(&self, profile: &ServerProfile, mdm: &MdmPolicy) -> Result<(), ProxyError> {
        let origin = mdm.effective_server_url(profile)?;
        let key = CredentialKey::new(&origin, &profile.device_id)?;
        let refresh = self.credentials.load_refresh_token(&key)?;
        let access = self
            .access_tokens
            .read()
            .await
            .get(key.account_name())
            .map(|c| c.token.clone());

        if let Some(access_token) = access {
            let url = format!("{origin}{NATIVE_LOGOUT_PATH}");
            let body = NativeLogoutRequest {
                refresh_token: refresh.as_ref().map(SecretToken::expose),
                device_id: &profile.device_id,
            };
            // Best-effort remote revocation; always clear local credentials afterward.
            let _ = self
                .client
                .post(&url)
                .header(AUTHORIZATION, format!("Bearer {}", access_token.as_str()))
                .json(&body)
                .send()
                .await;
        }

        self.clear_local_session(&key).await?;
        Ok(())
    }

    /// Executes an authenticated HTTPS REST request against the active server origin with
    /// automatic single-flight token refresh on `401 Unauthorized`.
    pub async fn request(
        &self,
        profile: &ServerProfile,
        mdm: &MdmPolicy,
        req: ProxyHttpRequest,
    ) -> Result<ProxyHttpResponse, ProxyError> {
        let origin = mdm.effective_server_url(profile)?;
        let clean_path = validate_relative_api_path(&req.path)?;
        let method = Method::from_bytes(req.method.trim().to_ascii_uppercase().as_bytes())
            .map_err(|_| ProxyError::InvalidMethod(req.method.clone()))?;
        let key = CredentialKey::new(&origin, &profile.device_id)?;
        let full_url = format!("{origin}{clean_path}");

        let token = self
            .ensure_access_token(&origin, &profile.device_id, &key, false)
            .await?;

        let first_resp = self
            .send_once(
                &method,
                &full_url,
                &req.headers,
                req.body.as_deref(),
                &token,
            )
            .await?;

        if first_resp.status() == StatusCode::UNAUTHORIZED {
            let refreshed = self
                .refresh_single_flight(&origin, &profile.device_id, &key, Some(token.as_str()))
                .await?;
            let retry_resp = self
                .send_once(
                    &method,
                    &full_url,
                    &req.headers,
                    req.body.as_deref(),
                    &refreshed,
                )
                .await?;
            return convert_response(retry_resp).await;
        }

        convert_response(first_resp).await
    }

    /// Opens an authenticated WebSocket stream to `<ws_origin><ws_path>`, attaching
    /// `Authorization: Bearer <jwt>` in the upgrade HTTP header (never `?access_token=` in URL).
    pub async fn connect_ws(
        &self,
        profile: &ServerProfile,
        mdm: &MdmPolicy,
        ws_path: &str,
    ) -> Result<DesktopWsStream, ProxyError> {
        let origin = mdm.effective_server_url(profile)?;
        let clean_path = validate_relative_ws_path(ws_path)?;
        let ws_url = build_ws_url(&origin, &clean_path)?;
        let key = CredentialKey::new(&origin, &profile.device_id)?;

        let token = self
            .ensure_access_token(&origin, &profile.device_id, &key, false)
            .await?;

        match self.dial_ws(&ws_url, token.as_str()).await {
            Ok(stream) => Ok(stream),
            Err(WsError::Http(resp))
                if resp.status() == StatusCode::UNAUTHORIZED
                    || resp.status() == StatusCode::FORBIDDEN =>
            {
                let refreshed = self
                    .refresh_single_flight(&origin, &profile.device_id, &key, Some(token.as_str()))
                    .await?;
                self.dial_ws(&ws_url, refreshed.as_str())
                    .await
                    .map_err(|e| ProxyError::WebSocket(e.to_string()))
            }
            Err(err) => Err(ProxyError::WebSocket(err.to_string())),
        }
    }

    async fn dial_ws(&self, ws_url: &str, access_token: &str) -> Result<DesktopWsStream, WsError> {
        let mut request = ws_url.into_client_request()?;
        let bearer = HeaderValue::from_str(&format!("Bearer {access_token}"))
            .map_err(|e| WsError::HttpFormat(e.into()))?;
        request.headers_mut().insert(AUTHORIZATION, bearer);
        let (stream, _response) = connect_async(request).await?;
        Ok(stream)
    }

    async fn exchange_and_persist_tokens<T: Serialize>(
        &self,
        origin: &str,
        device_id: &str,
        url: &str,
        payload: &T,
    ) -> Result<AuthSessionSummary, ProxyError> {
        let resp = self
            .client
            .post(url)
            .json(payload)
            .send()
            .await
            .map_err(|e| ProxyError::Http(e.to_string()))?;

        let status = resp.status();
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            return Err(ProxyError::RemoteAuthError {
                status: status.as_u16(),
                body,
            });
        }

        let tokens: NativeTokenResponse = resp
            .json()
            .await
            .map_err(|e| ProxyError::Http(format!("invalid native token response: {e}")))?;

        let key = CredentialKey::new(origin, device_id)?;
        let secret_refresh = SecretToken::new(tokens.refresh_token)?;
        self.credentials
            .store_refresh_token(&key, &secret_refresh)?;

        let expires_in = tokens.expires_in.max(60);
        self.store_access_token(&key, tokens.access_token, expires_in)
            .await;

        Ok(AuthSessionSummary {
            authenticated: true,
            device_id: device_id.to_string(),
            server_url: origin.to_string(),
            expires_in,
        })
    }

    async fn send_once(
        &self,
        method: &Method,
        full_url: &str,
        headers: &HashMap<String, String>,
        body: Option<&str>,
        access_token: &Zeroizing<String>,
    ) -> Result<reqwest::Response, ProxyError> {
        let mut builder = self.client.request(method.clone(), full_url);
        for (name, value) in headers {
            // Rust host exclusively owns Authorization, Cookie, and Host headers.
            if name.eq_ignore_ascii_case(AUTHORIZATION.as_str())
                || name.eq_ignore_ascii_case(COOKIE.as_str())
                || name.eq_ignore_ascii_case(HOST.as_str())
            {
                continue;
            }
            builder = builder.header(name.as_str(), value.as_str());
        }
        builder = builder.header(AUTHORIZATION, format!("Bearer {}", access_token.as_str()));
        if let Some(payload) = body {
            builder = builder.body(payload.to_string());
        }
        builder
            .send()
            .await
            .map_err(|e| ProxyError::Http(e.to_string()))
    }

    async fn ensure_access_token(
        &self,
        origin: &str,
        device_id: &str,
        key: &CredentialKey,
        force_refresh: bool,
    ) -> Result<Zeroizing<String>, ProxyError> {
        if !force_refresh {
            if let Some(cached) = self.access_tokens.read().await.get(key.account_name()) {
                if cached.is_fresh() {
                    return Ok(cached.token.clone());
                }
            }
        }
        self.refresh_single_flight(origin, device_id, key, None)
            .await
    }

    async fn refresh_single_flight(
        &self,
        origin: &str,
        device_id: &str,
        key: &CredentialKey,
        failed_token: Option<&str>,
    ) -> Result<Zeroizing<String>, ProxyError> {
        let _guard = self.refresh_lock.lock().await;

        // Re-check cache after acquiring single-flight lock: another concurrent request may
        // have already rotated the token while we waited.
        if let Some(cached) = self.access_tokens.read().await.get(key.account_name()) {
            let differs_from_failed = failed_token
                .map(|failed| cached.token.as_str() != failed)
                .unwrap_or(true);
            if differs_from_failed && cached.is_fresh() {
                return Ok(cached.token.clone());
            }
        }

        let Some(refresh_token) = self.credentials.load_refresh_token(key)? else {
            return Err(ProxyError::Unauthenticated);
        };

        let url = format!("{origin}{NATIVE_REFRESH_PATH}");
        let body = NativeRefreshRequest {
            refresh_token: refresh_token.expose(),
            device_id,
        };

        let resp = self
            .client
            .post(&url)
            .json(&body)
            .send()
            .await
            .map_err(|e| ProxyError::Http(e.to_string()))?;

        if resp.status() == StatusCode::UNAUTHORIZED || resp.status() == StatusCode::FORBIDDEN {
            // Replay detected or token family revoked: purge local state fail-closed.
            self.clear_local_session(key).await?;
            return Err(ProxyError::Unauthenticated);
        }

        if !resp.status().is_success() {
            let status = resp.status().as_u16();
            let text = resp.text().await.unwrap_or_default();
            return Err(ProxyError::RemoteAuthError { status, body: text });
        }

        let rotated: NativeTokenResponse = resp
            .json()
            .await
            .map_err(|e| ProxyError::Http(format!("invalid native refresh response: {e}")))?;

        let new_refresh = SecretToken::new(rotated.refresh_token)?;
        self.credentials.store_refresh_token(key, &new_refresh)?;

        let expires_in = rotated.expires_in.max(60);
        let new_access = self
            .store_access_token(key, rotated.access_token, expires_in)
            .await;
        Ok(new_access)
    }

    async fn store_access_token(
        &self,
        key: &CredentialKey,
        raw_access_token: String,
        expires_in_secs: u64,
    ) -> Zeroizing<String> {
        let token = Zeroizing::new(raw_access_token);
        let expires_at = Instant::now() + Duration::from_secs(expires_in_secs);
        self.access_tokens.write().await.insert(
            key.account_name().to_string(),
            CachedAccessToken {
                token: token.clone(),
                expires_at,
            },
        );
        token
    }

    async fn clear_local_session(&self, key: &CredentialKey) -> Result<(), ProxyError> {
        self.access_tokens.write().await.remove(key.account_name());
        self.credentials.delete_refresh_token(key)?;
        Ok(())
    }

    /// Helper for draining one text message from an open WebSocket stream (used in integration tests
    /// and the WS relay loop in `lib.rs`).
    pub async fn next_text_frame(stream: &mut DesktopWsStream) -> Option<Result<String, String>> {
        while let Some(item) = stream.next().await {
            match item {
                Ok(msg) if msg.is_text() => {
                    return Some(Ok(msg.into_text().unwrap_or_default().to_string()));
                }
                Ok(msg) if msg.is_close() => return None,
                Ok(_) => continue,
                Err(err) => return Some(Err(err.to_string())),
            }
        }
        None
    }
}

async fn convert_response(resp: reqwest::Response) -> Result<ProxyHttpResponse, ProxyError> {
    let status = resp.status().as_u16();
    let mut headers = HashMap::new();
    for (name, value) in resp.headers() {
        // Strip Set-Cookie so WebView JS never handles auth cookies.
        if name == SET_COOKIE {
            continue;
        }
        if let Ok(v) = value.to_str() {
            headers.insert(name.as_str().to_string(), v.to_string());
        }
    }
    let body = resp
        .text()
        .await
        .map_err(|e| ProxyError::Http(e.to_string()))?;
    Ok(ProxyHttpResponse {
        status,
        headers,
        body,
    })
}

/// Validates a relative HTTP API path to prevent cross-origin SSRF/host smuggling.
pub fn validate_relative_api_path(raw: &str) -> Result<String, ProxyError> {
    let trimmed = raw.trim();
    if !trimmed.starts_with('/') || trimmed.starts_with("//") || trimmed.starts_with("/\\") {
        return Err(ProxyError::InvalidPath(
            "API path must be a single-origin relative path starting with '/'".to_string(),
        ));
    }
    if trimmed.contains('\r') || trimmed.contains('\n') || trimmed.contains('\0') {
        return Err(ProxyError::InvalidPath(
            "control characters are forbidden in API path".to_string(),
        ));
    }
    Ok(trimmed.to_string())
}

/// Validates a relative WebSocket path and enforces zero query-param access tokens (ADR-0045 §3.4).
pub fn validate_relative_ws_path(raw: &str) -> Result<String, ProxyError> {
    let clean = validate_relative_api_path(raw)?;
    if !clean.starts_with("/ws/") {
        return Err(ProxyError::InvalidPath(
            "WebSocket path must start with '/ws/'".to_string(),
        ));
    }
    let lower = clean.to_ascii_lowercase();
    if lower.contains("access_token=") {
        return Err(ProxyError::InvalidPath(
            "access_token query parameters are forbidden; desktop WS uses Authorization header"
                .to_string(),
        ));
    }
    Ok(clean)
}

/// Converts a validated HTTP(S) origin + relative `/ws/...` path into a `ws://` or `wss://` URL.
pub fn build_ws_url(server_origin: &str, ws_path: &str) -> Result<String, ProxyError> {
    let mut parsed =
        Url::parse(server_origin).map_err(|e| ProxyError::InvalidPath(e.to_string()))?;
    match parsed.scheme() {
        "https" => {
            parsed
                .set_scheme("wss")
                .map_err(|_| ProxyError::InvalidPath("failed to set wss scheme".to_string()))?;
        }
        "http" => {
            parsed
                .set_scheme("ws")
                .map_err(|_| ProxyError::InvalidPath("failed to set ws scheme".to_string()))?;
        }
        other => {
            return Err(ProxyError::InvalidPath(format!(
                "unsupported server scheme '{other}'"
            )));
        }
    }
    let base = parsed.as_str().trim_end_matches('/');
    Ok(format!("{base}{ws_path}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::keychain::InMemoryCredentialStore;
    use futures_util::SinkExt;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;
    use tokio_tungstenite::tungstenite::Message;

    #[test]
    fn rejects_smuggled_http_and_ws_paths() {
        assert!(validate_relative_api_path("/api/v1/chat/sessions").is_ok());
        assert!(validate_relative_api_path("https://evil.example/api").is_err());
        assert!(validate_relative_api_path("//evil.example/api").is_err());
        assert!(validate_relative_api_path("/api\r\nX-Injected: 1").is_err());

        assert!(validate_relative_ws_path("/ws/chat/stream-123").is_ok());
        assert!(validate_relative_ws_path("/api/v1/chat").is_err());
        assert!(validate_relative_ws_path("/ws/chat/s1?access_token=leaked").is_err());

        assert_eq!(
            build_ws_url("https://lumen.corp.example", "/ws/chat/s1").unwrap(),
            "wss://lumen.corp.example/ws/chat/s1"
        );
        assert_eq!(
            build_ws_url("http://127.0.0.1:47181", "/ws/chat/s1").unwrap(),
            "ws://127.0.0.1:47181/ws/chat/s1"
        );
    }

    #[tokio::test]
    async fn http_proxy_injects_bearer_and_refreshes_transparently_on_401() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();

        // Spawn lightweight mock backend exercising:
        // 1) POST /api/v1/auth/native/token -> issues access_v1 + refresh_v1
        // 2) GET /api/v1/me with access_v1 -> returns 401 (forces transparent refresh)
        // 3) POST /api/v1/auth/native/refresh with refresh_v1 -> rotates to access_v2 + refresh_v2
        // 4) GET /api/v1/me with access_v2 -> returns 200 OK (+ Set-Cookie that proxy must strip)
        let server_task = tokio::spawn(async move {
            for _ in 0..4 {
                let (mut socket, _) = listener.accept().await.unwrap();
                let mut buf = vec![0u8; 8192];
                let n = socket.read(&mut buf).await.unwrap();
                let req_str = String::from_utf8_lossy(&buf[..n]);
                let first_line = req_str.lines().next().unwrap_or("");

                let response = if first_line.starts_with("POST /api/v1/auth/native/token ") {
                    let body = r#"{"access_token":"access_v1","token_type":"bearer","expires_in":900,"refresh_token":"refresh_v1"}"#;
                    format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    )
                } else if first_line.starts_with("GET /api/v1/me ")
                    && req_str.contains("authorization: Bearer access_v1")
                {
                    let body = r#"{"detail":"expired"}"#;
                    format!(
                        "HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    )
                } else if first_line.starts_with("POST /api/v1/auth/native/refresh ")
                    && req_str.contains("refresh_v1")
                {
                    let body = r#"{"access_token":"access_v2","token_type":"bearer","expires_in":900,"refresh_token":"refresh_v2"}"#;
                    format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    )
                } else if first_line.starts_with("GET /api/v1/me ")
                    && req_str.contains("authorization: Bearer access_v2")
                {
                    let body = r#"{"email":"kw@lumen.example"}"#;
                    format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nSet-Cookie: should_be_stripped=1\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    )
                } else {
                    panic!("unexpected HTTP request:\n{req_str}");
                };

                socket.write_all(response.as_bytes()).await.unwrap();
            }
        });

        let store = Arc::new(InMemoryCredentialStore::new());
        let proxy = HttpWsProxy::new(store.clone()).unwrap();
        let profile = ServerProfile::new("Test", &format!("http://{addr}"), true).unwrap();
        let mdm = MdmPolicy::default();

        let summary = proxy
            .login_with_password(&profile, &mdm, "kw@lumen.example", "pw")
            .await
            .unwrap();
        assert!(summary.authenticated);

        let key = CredentialKey::new(&profile.server_url, &profile.device_id).unwrap();
        assert_eq!(
            store.load_refresh_token(&key).unwrap().unwrap().expose(),
            "refresh_v1"
        );

        // Request tries access_v1 -> 401 -> rotates refresh_v1 -> refresh_v2 -> retries with access_v2.
        let mut caller_headers = HashMap::new();
        caller_headers.insert("Authorization".to_string(), "Bearer forged".to_string());
        let resp = proxy
            .request(
                &profile,
                &mdm,
                ProxyHttpRequest {
                    method: "GET".to_string(),
                    path: "/api/v1/me".to_string(),
                    headers: caller_headers,
                    body: None,
                },
            )
            .await
            .unwrap();

        assert_eq!(resp.status, 200);
        assert!(resp.body.contains("kw@lumen.example"));
        // Verify Set-Cookie was stripped before returning to WebView.
        assert!(!resp.headers.contains_key("set-cookie"));
        // Verify rotated refresh token was atomically persisted into Keychain store.
        assert_eq!(
            store.load_refresh_token(&key).unwrap().unwrap().expose(),
            "refresh_v2"
        );

        server_task.await.unwrap();
    }

    #[tokio::test]
    async fn ws_proxy_sends_authorization_bearer_header_with_zero_query_token() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();

        let server_task = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let mut observed_auth: Option<String> = None;
            let mut observed_uri: Option<String> = None;

            let mut ws = tokio_tungstenite::accept_hdr_async(
                stream,
                |req: &tokio_tungstenite::tungstenite::handshake::server::Request,
                 resp: tokio_tungstenite::tungstenite::handshake::server::Response| {
                    observed_uri = Some(req.uri().to_string());
                    observed_auth = req
                        .headers()
                        .get(AUTHORIZATION)
                        .and_then(|v| v.to_str().ok())
                        .map(ToString::to_string);
                    Ok(resp)
                },
            )
            .await
            .unwrap();

            assert_eq!(observed_uri.as_deref(), Some("/ws/chat/stream-42"));
            assert_eq!(observed_auth.as_deref(), Some("Bearer ws_jwt_secret"));

            ws.send(Message::Text(r#"{"type":"delta","text":"hello"}"#.into()))
                .await
                .unwrap();
            ws.close(None).await.unwrap();
        });

        let store = Arc::new(InMemoryCredentialStore::new());
        let proxy = HttpWsProxy::new(store).unwrap();
        let profile = ServerProfile::new("WS", &format!("http://{addr}"), true).unwrap();
        let mdm = MdmPolicy::default();
        let key = CredentialKey::new(&profile.server_url, &profile.device_id).unwrap();
        proxy
            .store_access_token(&key, "ws_jwt_secret".to_string(), 900)
            .await;

        let mut stream = proxy
            .connect_ws(&profile, &mdm, "/ws/chat/stream-42")
            .await
            .unwrap();
        let frame = HttpWsProxy::next_text_frame(&mut stream)
            .await
            .unwrap()
            .unwrap();
        assert!(frame.contains("hello"));

        server_task.await.unwrap();
    }

    #[tokio::test]
    async fn revoked_or_replayed_refresh_token_purges_keychain_and_memory_fail_closed() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();

        let server_task = tokio::spawn(async move {
            for _ in 0..2 {
                let (mut socket, _) = listener.accept().await.unwrap();
                let mut buf = vec![0u8; 4096];
                let _ = socket.read(&mut buf).await.unwrap();
                let body = r#"{"detail":"token_family_revoked"}"#;
                let resp = format!(
                    "HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                socket.write_all(resp.as_bytes()).await.unwrap();
            }
        });

        let store = Arc::new(InMemoryCredentialStore::new());
        let proxy = HttpWsProxy::new(store.clone()).unwrap();
        let profile = ServerProfile::new("Revoked", &format!("http://{addr}"), true).unwrap();
        let mdm = MdmPolicy::default();
        let key = CredentialKey::new(&profile.server_url, &profile.device_id).unwrap();

        store
            .store_refresh_token(&key, &SecretToken::new("rt_replayed").unwrap())
            .unwrap();
        proxy
            .store_access_token(&key, "expired_jwt".to_string(), 900)
            .await;

        let err = proxy
            .request(
                &profile,
                &mdm,
                ProxyHttpRequest {
                    method: "GET".to_string(),
                    path: "/api/v1/me".to_string(),
                    headers: HashMap::new(),
                    body: None,
                },
            )
            .await
            .unwrap_err();
        assert!(matches!(err, ProxyError::Unauthenticated));
        // Both Keychain refresh token and in-memory access token must be purged.
        assert_eq!(store.load_refresh_token(&key).unwrap(), None);
        assert!(
            !proxy
                .has_session(&profile.server_url, &profile.device_id)
                .await
        );

        server_task.await.unwrap();
    }
}
