//! Lumen Copilot Tauri v2 desktop host library (ADR-0045, Issue #1119).
//!
//! Responsibilities owned exclusively by this Rust host:
//! - Persisted `ServerProfile` configuration, default lax posture (`auto_approve` +
//!   `workspace_scoped`), runtime tightening knobs, and MDM policy seam (`config.rs`).
//! - OS Keychain / Windows Credential Manager refresh-token custody (`keychain.rs`).
//! - Authenticated HTTPS REST & WSS transport proxy with single-flight refresh (`proxy.rs`).
//! - Canonical workspace path containment & sensitive-path denylist (`workspace.rs`).
//! - Local `stdio` MCP server host & remote governance bridge (`local_mcp.rs`).
//! - System tray, `CmdOrCtrl+Shift+Space` global shortcut, and strict main-window IPC commands.

pub mod config;
pub mod exec_tools;
pub mod fs_tools;
pub mod keychain;
pub mod local_mcp;
pub mod mdm;
pub mod proxy;
pub mod updater;
pub mod workspace;

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, State};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};
use tokio::sync::RwLock;
use tokio::task::JoinHandle;
use uuid::Uuid;

use crate::config::{
    default_config_path, DesktopConfig, EffectivePosture, LocalApprovalMode, LocalSandboxMode,
    MdmPolicy, MdmPolicyLoader, MountedWorkspace, ServerProfile, ShellPreferences,
    SystemMdmPolicyLoader, WorkspaceAdvertisement,
};
use crate::exec_tools::{
    build_approval_prompt, cancel_local_exec as cancel_exec_in_registry,
    run_local_exec_with_callback, ApprovalGrant, ApprovalRegistry, ExecPolicyContext, ExecRegistry,
    LocalExecApprovalPrompt, LocalExecRequest, LocalExecResult, DEFAULT_APPROVAL_TTL_SECS,
};
use crate::fs_tools::{
    ApprovalStore, FsListInput, FsListResult, FsPatchInput, FsPolicyContext, FsReadInput,
    FsReadResult, FsSearchInput, FsSearchResult, FsToolOutcome, FsUndoInput, FsUndoResult,
    FsWriteInput, FsWriteResult, UndoStore,
};
use crate::keychain::{CredentialStore, OsKeychainStore};
use crate::local_mcp::{
    LocalApprovalAttestation, LocalMcpCallResult, LocalMcpCapabilitiesAdvertisement, LocalMcpHost,
    LocalMcpServerConfig, LocalMcpServerStatus,
};
use crate::mdm::{build_mdm_policy_status, MdmPolicySource, MdmPolicyStatus};
use crate::proxy::{
    AuthSessionSummary, HealthProbeResult, HttpWsProxy, ProxyHttpRequest, ProxyHttpResponse,
};
use crate::updater::{
    check_for_update, current_target_platform, CheckUpdateInput, UpdateCheckOutcome,
    CURRENT_APP_VERSION,
};
use crate::workspace::validate_workspace_root_for_mount;

const MAIN_WINDOW_LABEL: &str = "main";
const TRAY_ID: &str = "lumen-tray";
const EVENT_QUICK_ASK: &str = "lumen://quick-ask";
const EVENT_WS_MESSAGE: &str = "lumen://ws-message";
const EVENT_WS_CLOSED: &str = "lumen://ws-closed";
const EVENT_EXEC_OUTPUT: &str = "lumen://exec-output";

/// Shared Rust host state managed by Tauri.
pub struct AppState {
    pub config_path: PathBuf,
    pub config: RwLock<DesktopConfig>,
    pub mdm: MdmPolicy,
    pub mdm_source: MdmPolicySource,
    pub proxy: Arc<HttpWsProxy>,
    pub local_mcp: Arc<LocalMcpHost>,
    pub ws_tasks: RwLock<HashMap<String, JoinHandle<()>>>,
    pub undo_store: Arc<UndoStore>,
    pub approval_store: Arc<ApprovalStore>,
    pub exec_registry: Arc<ExecRegistry>,
    pub exec_approvals: Arc<ApprovalRegistry>,
}

impl AppState {
    pub fn initialize(
        config_path: PathBuf,
        mdm_loader: &dyn MdmPolicyLoader,
        credentials: Arc<dyn CredentialStore>,
    ) -> Result<Self, String> {
        let loaded_mdm = mdm_loader.load_with_source().map_err(|e| e.to_string())?;
        let config = DesktopConfig::load_or_default(&config_path).map_err(|e| e.to_string())?;
        let proxy = Arc::new(HttpWsProxy::new(credentials).map_err(|e| e.to_string())?);
        let local_mcp = Arc::new(LocalMcpHost::new());
        Ok(Self {
            config_path,
            config: RwLock::new(config),
            mdm: loaded_mdm.policy,
            mdm_source: loaded_mdm.source,
            proxy,
            local_mcp,
            ws_tasks: RwLock::new(HashMap::new()),
            undo_store: Arc::new(UndoStore::new()),
            approval_store: Arc::new(ApprovalStore::new()),
            exec_registry: Arc::new(ExecRegistry::new()),
            exec_approvals: Arc::new(ApprovalRegistry::new()),
        })
    }

    async fn active_profile_cloned(&self) -> Result<ServerProfile, String> {
        self.config
            .read()
            .await
            .active_profile()
            .cloned()
            .ok_or_else(|| "no active server profile configured".to_string())
    }

    async fn fs_policy_context(&self, workspace_id: &str) -> Result<FsPolicyContext, String> {
        let profile = self.active_profile_cloned().await?;
        let app_data_dir = self.config_path.parent().map(PathBuf::from);
        FsPolicyContext::from_profile(&profile, &self.mdm, workspace_id, app_data_dir, None, None)
            .map_err(|e| e.to_string())
    }
}

/// Sanitized desktop status payload exposed to the main WebView.
/// Strictly excludes raw tokens, Keychain contents, and raw workstation paths.
#[derive(Debug, Clone, Serialize)]
pub struct RuntimeStatus {
    pub active_profile_id: String,
    pub active_server_url: String,
    pub device_id: String,
    pub authenticated: bool,
    pub posture: EffectivePosture,
    pub shell: ShellPreferences,
    pub workspaces: Vec<WorkspaceAdvertisement>,
}

#[derive(Debug, Deserialize)]
pub struct SaveServerProfileInput {
    pub id: Option<String>,
    pub name: String,
    pub server_url: String,
    #[serde(default)]
    pub allow_insecure_local_dev: bool,
    #[serde(default)]
    pub activate: bool,
}

#[derive(Debug, Deserialize)]
pub struct UpdateLocalPostureInput {
    pub local_approval_mode: Option<LocalApprovalMode>,
    pub local_sandbox_mode: Option<LocalSandboxMode>,
}

#[derive(Debug, Deserialize)]
pub struct PasswordLoginInput {
    pub email: String,
    pub password: String,
}

#[derive(Debug, Deserialize)]
pub struct PkceExchangeInput {
    pub code: String,
    pub code_verifier: String,
    pub redirect_uri: String,
}

#[derive(Debug, Deserialize)]
pub struct MountWorkspaceInput {
    pub path: String,
    pub label: Option<String>,
    #[serde(default)]
    pub read_only: bool,
    #[serde(default)]
    pub allow_dotenv: bool,
}

#[derive(Debug, Deserialize)]
pub struct LocalMcpCallToolInput {
    pub tool_name: String,
    pub arguments: serde_json::Value,
    #[serde(default)]
    pub approval: Option<LocalApprovalAttestation>,
    #[serde(default)]
    pub timeout_ms: Option<u64>,
}

#[derive(Debug, Clone, Serialize)]
struct WsEventPayload {
    connection_id: String,
    payload: String,
}

#[derive(Debug, Clone, Serialize)]
struct WsClosedPayload {
    connection_id: String,
    reason: Option<String>,
}

#[tauri::command]
async fn get_runtime_status(state: State<'_, AppState>) -> Result<RuntimeStatus, String> {
    let cfg = state.config.read().await.clone();
    let profile = cfg
        .active_profile()
        .cloned()
        .ok_or_else(|| "no active server profile configured".to_string())?;
    let active_server_url = state
        .mdm
        .effective_server_url(&profile)
        .map_err(|e| e.to_string())?;
    let authenticated = state
        .proxy
        .has_session(&active_server_url, &profile.device_id)
        .await;
    let posture = state
        .mdm
        .resolve_effective_posture(&profile, None, None, None, None);
    let workspaces = profile
        .mounted_workspaces
        .iter()
        .map(MountedWorkspace::to_wire_advertisement)
        .collect();

    Ok(RuntimeStatus {
        active_profile_id: profile.id,
        active_server_url,
        device_id: profile.device_id,
        authenticated,
        posture,
        shell: cfg.shell,
        workspaces,
    })
}

#[tauri::command]
async fn get_server_profiles(state: State<'_, AppState>) -> Result<DesktopConfig, String> {
    Ok(state.config.read().await.clone())
}

#[tauri::command]
async fn probe_server_health(
    state: State<'_, AppState>,
    server_url: String,
    allow_insecure_local_dev: bool,
) -> Result<HealthProbeResult, String> {
    state
        .proxy
        .probe_health(
            &server_url,
            allow_insecure_local_dev,
            state.mdm.server_url.is_some(),
        )
        .await
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn save_server_profile(
    state: State<'_, AppState>,
    input: SaveServerProfileInput,
) -> Result<ServerProfile, String> {
    let mut cfg = state.config.write().await;
    let profile = if let Some(existing_id) = input.id {
        if let Some(existing) = cfg.profiles.iter().find(|p| p.id == existing_id).cloned() {
            ServerProfile {
                name: input.name,
                server_url: input.server_url,
                allow_insecure_local_dev: input.allow_insecure_local_dev,
                ..existing
            }
        } else {
            let mut created = ServerProfile::new(
                input.name,
                &input.server_url,
                input.allow_insecure_local_dev,
            )
            .map_err(|e| e.to_string())?;
            created.id = existing_id;
            created
        }
    } else {
        ServerProfile::new(
            input.name,
            &input.server_url,
            input.allow_insecure_local_dev,
        )
        .map_err(|e| e.to_string())?
    };

    let saved = cfg
        .upsert_profile(profile, &state.mdm)
        .map_err(|e| e.to_string())?;
    if input.activate {
        cfg.active_profile_id = saved.id.clone();
    }
    cfg.save_atomic(&state.config_path)
        .map_err(|e| e.to_string())?;
    Ok(saved)
}

#[tauri::command]
async fn switch_server_profile(
    state: State<'_, AppState>,
    profile_id: String,
) -> Result<ServerProfile, String> {
    let mut cfg = state.config.write().await;
    let active = cfg
        .switch_active_profile(&profile_id, &state.mdm)
        .map_err(|e| e.to_string())?
        .clone();
    cfg.save_atomic(&state.config_path)
        .map_err(|e| e.to_string())?;
    Ok(active)
}

#[tauri::command]
async fn update_local_posture(
    state: State<'_, AppState>,
    input: UpdateLocalPostureInput,
) -> Result<EffectivePosture, String> {
    let mut cfg = state.config.write().await;
    let profile = cfg
        .active_profile_mut()
        .ok_or_else(|| "no active server profile configured".to_string())?;
    if let Some(approval) = input.local_approval_mode {
        profile.local_approval_mode = approval;
    }
    if let Some(sandbox) = input.local_sandbox_mode {
        profile.local_sandbox_mode = sandbox;
    }
    let posture = state
        .mdm
        .resolve_effective_posture(profile, None, None, None, None);
    cfg.save_atomic(&state.config_path)
        .map_err(|e| e.to_string())?;
    Ok(posture)
}

#[tauri::command]
async fn update_shell_preferences(
    app: AppHandle,
    state: State<'_, AppState>,
    prefs: ShellPreferences,
) -> Result<ShellPreferences, String> {
    apply_global_shortcut(&app, &prefs)?;
    apply_tray_visibility(&app, prefs.tray_enabled)?;

    let mut cfg = state.config.write().await;
    cfg.shell = prefs.clone();
    cfg.save_atomic(&state.config_path)
        .map_err(|e| e.to_string())?;
    Ok(prefs)
}

#[tauri::command]
async fn auth_native_login_password(
    state: State<'_, AppState>,
    input: PasswordLoginInput,
) -> Result<AuthSessionSummary, String> {
    let profile = state.active_profile_cloned().await?;
    state
        .proxy
        .login_with_password(&profile, &state.mdm, &input.email, &input.password)
        .await
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn auth_native_exchange_code(
    state: State<'_, AppState>,
    input: PkceExchangeInput,
) -> Result<AuthSessionSummary, String> {
    let profile = state.active_profile_cloned().await?;
    state
        .proxy
        .exchange_authorization_code(
            &profile,
            &state.mdm,
            &input.code,
            &input.code_verifier,
            &input.redirect_uri,
        )
        .await
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn auth_native_logout(state: State<'_, AppState>) -> Result<(), String> {
    let profile = state.active_profile_cloned().await?;
    state
        .proxy
        .logout(&profile, &state.mdm)
        .await
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn proxy_http_request(
    state: State<'_, AppState>,
    request: ProxyHttpRequest,
) -> Result<ProxyHttpResponse, String> {
    let profile = state.active_profile_cloned().await?;
    state
        .proxy
        .request(&profile, &state.mdm, request)
        .await
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn proxy_ws_connect(
    app: AppHandle,
    state: State<'_, AppState>,
    ws_path: String,
) -> Result<String, String> {
    let profile = state.active_profile_cloned().await?;
    let mut stream = state
        .proxy
        .connect_ws(&profile, &state.mdm, &ws_path)
        .await
        .map_err(|e| e.to_string())?;

    let connection_id = format!("ws_{}", Uuid::new_v4().simple());
    let conn_id_for_task = connection_id.clone();
    let app_handle = app.clone();

    let handle = tokio::spawn(async move {
        let mut close_reason = None;
        while let Some(frame) = HttpWsProxy::next_text_frame(&mut stream).await {
            match frame {
                Ok(payload) => {
                    let _ = app_handle.emit_to(
                        MAIN_WINDOW_LABEL,
                        EVENT_WS_MESSAGE,
                        WsEventPayload {
                            connection_id: conn_id_for_task.clone(),
                            payload,
                        },
                    );
                }
                Err(err) => {
                    close_reason = Some(err);
                    break;
                }
            }
        }
        let _ = app_handle.emit_to(
            MAIN_WINDOW_LABEL,
            EVENT_WS_CLOSED,
            WsClosedPayload {
                connection_id: conn_id_for_task,
                reason: close_reason,
            },
        );
    });

    state
        .ws_tasks
        .write()
        .await
        .insert(connection_id.clone(), handle);
    Ok(connection_id)
}

#[tauri::command]
async fn proxy_ws_disconnect(
    state: State<'_, AppState>,
    connection_id: String,
) -> Result<(), String> {
    if let Some(handle) = state.ws_tasks.write().await.remove(&connection_id) {
        handle.abort();
    }
    Ok(())
}

#[tauri::command]
async fn mount_workspace(
    state: State<'_, AppState>,
    input: MountWorkspaceInput,
) -> Result<WorkspaceAdvertisement, String> {
    let app_data_dir = state.config_path.parent();
    let canonical = validate_workspace_root_for_mount(
        &PathBuf::from(&input.path),
        &state.mdm.allowed_workspace_prefixes,
        app_data_dir,
    )
    .map_err(|e| e.to_string())?;

    let label = input
        .label
        .filter(|l| !l.trim().is_empty())
        .or_else(|| {
            canonical
                .file_name()
                .map(|n| n.to_string_lossy().to_string())
        })
        .unwrap_or_else(|| "workspace".to_string());

    let mounted = MountedWorkspace {
        id: format!("ws_{}", &Uuid::new_v4().simple().to_string()[..8]),
        label,
        root_path: canonical,
        read_only: input.read_only,
        allow_dotenv: input.allow_dotenv,
    };
    let wire = mounted.to_wire_advertisement();

    let mut cfg = state.config.write().await;
    let profile = cfg
        .active_profile_mut()
        .ok_or_else(|| "no active server profile configured".to_string())?;
    profile.mounted_workspaces.push(mounted);
    cfg.save_atomic(&state.config_path)
        .map_err(|e| e.to_string())?;

    Ok(wire)
}

#[tauri::command]
async fn unmount_workspace(state: State<'_, AppState>, workspace_id: String) -> Result<(), String> {
    let mut cfg = state.config.write().await;
    let profile = cfg
        .active_profile_mut()
        .ok_or_else(|| "no active server profile configured".to_string())?;
    profile.mounted_workspaces.retain(|w| w.id != workspace_id);
    cfg.save_atomic(&state.config_path)
        .map_err(|e| e.to_string())?;
    Ok(())
}

#[tauri::command]
async fn list_workspaces(
    state: State<'_, AppState>,
) -> Result<Vec<WorkspaceAdvertisement>, String> {
    let profile = state.active_profile_cloned().await?;
    Ok(profile
        .mounted_workspaces
        .iter()
        .map(MountedWorkspace::to_wire_advertisement)
        .collect())
}

#[tauri::command]
async fn local_fs_list(
    state: State<'_, AppState>,
    input: FsListInput,
) -> Result<FsToolOutcome<FsListResult>, String> {
    let ctx = state.fs_policy_context(&input.workspace_id).await?;
    let approvals = Arc::clone(&state.approval_store);
    tokio::task::spawn_blocking(move || fs_tools::local_fs_list(&ctx, &input, &approvals))
        .await
        .map_err(|e| format!("local_fs_list task failed: {e}"))?
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn local_fs_search(
    state: State<'_, AppState>,
    input: FsSearchInput,
) -> Result<FsToolOutcome<FsSearchResult>, String> {
    let ctx = state.fs_policy_context(&input.workspace_id).await?;
    let approvals = Arc::clone(&state.approval_store);
    tokio::task::spawn_blocking(move || fs_tools::local_fs_search(&ctx, &input, &approvals))
        .await
        .map_err(|e| format!("local_fs_search task failed: {e}"))?
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn local_fs_read(
    state: State<'_, AppState>,
    input: FsReadInput,
) -> Result<FsToolOutcome<FsReadResult>, String> {
    let ctx = state.fs_policy_context(&input.workspace_id).await?;
    let approvals = Arc::clone(&state.approval_store);
    tokio::task::spawn_blocking(move || fs_tools::local_fs_read(&ctx, &input, &approvals))
        .await
        .map_err(|e| format!("local_fs_read task failed: {e}"))?
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn local_fs_write(
    state: State<'_, AppState>,
    input: FsWriteInput,
) -> Result<FsToolOutcome<FsWriteResult>, String> {
    let ctx = state.fs_policy_context(&input.workspace_id).await?;
    let undo = Arc::clone(&state.undo_store);
    let approvals = Arc::clone(&state.approval_store);
    tokio::task::spawn_blocking(move || fs_tools::local_fs_write(&ctx, &input, &undo, &approvals))
        .await
        .map_err(|e| format!("local_fs_write task failed: {e}"))?
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn local_fs_patch(
    state: State<'_, AppState>,
    input: FsPatchInput,
) -> Result<FsToolOutcome<FsWriteResult>, String> {
    let ctx = state.fs_policy_context(&input.workspace_id).await?;
    let undo = Arc::clone(&state.undo_store);
    let approvals = Arc::clone(&state.approval_store);
    tokio::task::spawn_blocking(move || fs_tools::local_fs_patch(&ctx, &input, &undo, &approvals))
        .await
        .map_err(|e| format!("local_fs_patch task failed: {e}"))?
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn local_fs_undo(
    state: State<'_, AppState>,
    input: FsUndoInput,
) -> Result<FsUndoResult, String> {
    let profile = state.active_profile_cloned().await?;
    let mdm = state.mdm.clone();
    let app_data_dir = state.config_path.parent().map(PathBuf::from);
    let undo = Arc::clone(&state.undo_store);
    tokio::task::spawn_blocking(move || {
        fs_tools::local_fs_undo(&profile, &mdm, app_data_dir, &input, &undo)
    })
    .await
    .map_err(|e| format!("local_fs_undo task failed: {e}"))?
    .map_err(|e| e.to_string())
}

#[tauri::command]
async fn local_mcp_start_server(
    state: State<'_, AppState>,
    config: LocalMcpServerConfig,
) -> Result<LocalMcpServerStatus, String> {
    state
        .local_mcp
        .start_server(config, &state.mdm, None)
        .await
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn local_mcp_stop_server(state: State<'_, AppState>, slug: String) -> Result<(), String> {
    state
        .local_mcp
        .stop_server(&slug)
        .await
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn local_mcp_list_servers(
    state: State<'_, AppState>,
) -> Result<Vec<LocalMcpServerStatus>, String> {
    Ok(state.local_mcp.list_servers().await)
}

#[tauri::command]
async fn local_mcp_advertised_tools(
    state: State<'_, AppState>,
) -> Result<LocalMcpCapabilitiesAdvertisement, String> {
    Ok(state.local_mcp.capabilities_advertisement(&state.mdm).await)
}

#[tauri::command]
async fn local_mcp_call_tool(
    state: State<'_, AppState>,
    input: LocalMcpCallToolInput,
) -> Result<LocalMcpCallResult, String> {
    let cfg = state.config.read().await.clone();
    let timeout_override = input.timeout_ms.map(Duration::from_millis);
    Ok(state
        .local_mcp
        .call_tool_with_config(
            &input.tool_name,
            input.arguments,
            &cfg,
            &state.mdm,
            input.approval.as_ref(),
            timeout_override,
        )
        .await)
}

#[tauri::command]
async fn preview_local_exec(
    state: State<'_, AppState>,
    request: LocalExecRequest,
) -> Result<LocalExecApprovalPrompt, String> {
    let cfg = state.config.read().await.clone();
    let policy = ExecPolicyContext::from_config(
        &cfg,
        &state.mdm,
        None,
        None,
        None,
        None,
        state.config_path.parent().map(PathBuf::from),
    )
    .map_err(|e| e.to_string())?;
    build_approval_prompt(&request, &policy).map_err(|e| e.to_string())
}

#[tauri::command]
async fn approve_local_exec(
    state: State<'_, AppState>,
    request: LocalExecRequest,
) -> Result<ApprovalGrant, String> {
    let cfg = state.config.read().await.clone();
    let policy = ExecPolicyContext::from_config(
        &cfg,
        &state.mdm,
        None,
        None,
        None,
        None,
        state.config_path.parent().map(PathBuf::from),
    )
    .map_err(|e| e.to_string())?;
    // Validate policy, workspace, cwd, and expected_args_hash before minting an approval token.
    build_approval_prompt(&request, &policy).map_err(|e| e.to_string())?;
    state
        .exec_approvals
        .issue_approval(&request, Duration::from_secs(DEFAULT_APPROVAL_TTL_SECS))
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn run_local_exec(
    app: AppHandle,
    state: State<'_, AppState>,
    request: LocalExecRequest,
) -> Result<LocalExecResult, String> {
    let cfg = state.config.read().await.clone();
    let policy = ExecPolicyContext::from_config(
        &cfg,
        &state.mdm,
        None,
        None,
        None,
        None,
        state.config_path.parent().map(PathBuf::from),
    )
    .map_err(|e| e.to_string())?;
    let app_handle = app.clone();
    run_local_exec_with_callback(
        &request,
        &policy,
        &state.exec_registry,
        &state.exec_approvals,
        move |chunk| {
            let _ = app_handle.emit_to(MAIN_WINDOW_LABEL, EVENT_EXEC_OUTPUT, chunk);
        },
    )
    .await
    .map_err(|e| e.to_string())
}

#[tauri::command]
async fn cancel_local_exec(state: State<'_, AppState>, call_id: String) -> Result<bool, String> {
    Ok(cancel_exec_in_registry(&state.exec_registry, &call_id))
}

#[tauri::command]
async fn get_mdm_policy_status(state: State<'_, AppState>) -> Result<MdmPolicyStatus, String> {
    let profile = state.active_profile_cloned().await?;
    build_mdm_policy_status(&state.mdm, &state.mdm_source, &profile, CURRENT_APP_VERSION)
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn check_desktop_update(
    state: State<'_, AppState>,
    input: Option<CheckUpdateInput>,
) -> Result<UpdateCheckOutcome, String> {
    let requested_channel = input.and_then(|i| i.channel);
    check_for_update(
        &state.mdm,
        requested_channel,
        CURRENT_APP_VERSION,
        current_target_platform(),
        None,
    )
    .await
    .map_err(|e| e.to_string())
}

fn toggle_main_window(app: &AppHandle, emit_quick_ask: bool) {
    if let Some(window) = app.get_webview_window(MAIN_WINDOW_LABEL) {
        let is_visible = window.is_visible().unwrap_or(false);
        if is_visible && !emit_quick_ask {
            let _ = window.hide();
        } else {
            let _ = window.show();
            let _ = window.unminimize();
            let _ = window.set_focus();
            if emit_quick_ask {
                let _ = app.emit_to(MAIN_WINDOW_LABEL, EVENT_QUICK_ASK, ());
            }
        }
    }
}

fn setup_tray(app: &AppHandle, visible: bool) -> Result<(), String> {
    let show_item = MenuItem::with_id(
        app,
        "toggle",
        "Show / Hide Lumen Copilot",
        true,
        None::<&str>,
    )
    .map_err(|e| e.to_string())?;
    let quick_ask_item = MenuItem::with_id(app, "quick_ask", "Quick Ask", true, None::<&str>)
        .map_err(|e| e.to_string())?;
    let quit_item = MenuItem::with_id(app, "quit", "Quit Lumen Copilot", true, None::<&str>)
        .map_err(|e| e.to_string())?;

    let menu = Menu::with_items(app, &[&show_item, &quick_ask_item, &quit_item])
        .map_err(|e| e.to_string())?;

    let mut builder = TrayIconBuilder::with_id(TRAY_ID)
        .menu(&menu)
        .tooltip("Lumen Copilot")
        .on_menu_event(|app, event| match event.id.as_ref() {
            "toggle" => toggle_main_window(app, false),
            "quick_ask" => toggle_main_window(app, true),
            "quit" => app.exit(0),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                toggle_main_window(tray.app_handle(), false);
            }
        });

    if let Some(icon) = app.default_window_icon().cloned() {
        builder = builder.icon(icon);
    }

    let tray = builder.build(app).map_err(|e| e.to_string())?;
    let _ = tray.set_visible(visible);
    Ok(())
}

fn apply_tray_visibility(app: &AppHandle, visible: bool) -> Result<(), String> {
    if let Some(tray) = app.tray_by_id(TRAY_ID) {
        tray.set_visible(visible).map_err(|e| e.to_string())?;
    }
    Ok(())
}

fn apply_global_shortcut(app: &AppHandle, prefs: &ShellPreferences) -> Result<(), String> {
    let manager = app.global_shortcut();
    let _ = manager.unregister_all();
    if !prefs.global_shortcut_enabled || prefs.global_shortcut.trim().is_empty() {
        return Ok(());
    }
    let shortcut = prefs.global_shortcut.trim();
    manager
        .on_shortcut(shortcut, |app_handle, _shortcut, event| {
            if event.state == ShortcutState::Pressed {
                toggle_main_window(app_handle, true);
            }
        })
        .map_err(|e| format!("failed to register global shortcut '{shortcut}': {e}"))
}

/// Runs the Tauri v2 desktop application.
#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let config_path = default_config_path();
    let mdm_loader = SystemMdmPolicyLoader::from_env();
    let credentials: Arc<dyn CredentialStore> = Arc::new(OsKeychainStore::default());
    let state = AppState::initialize(config_path, &mdm_loader, credentials)
        .expect("failed to initialize Lumen Copilot desktop state");

    let mut builder =
        tauri::Builder::default().plugin(tauri_plugin_global_shortcut::Builder::new().build());
    if !state.mdm.disable_auto_update.unwrap_or(false)
        && updater::configured_updater_public_key().is_ok()
    {
        builder = builder.plugin(tauri_plugin_updater::Builder::new().build());
    }

    builder
        .manage(state)
        .setup(|app| {
            let handle = app.handle().clone();
            let shell_prefs = {
                let st = app.state::<AppState>();
                tauri::async_runtime::block_on(async { st.config.read().await.shell.clone() })
            };
            if let Err(err) = setup_tray(&handle, shell_prefs.tray_enabled) {
                tracing::warn!("system tray initialization skipped: {err}");
            }
            if let Err(err) = apply_global_shortcut(&handle, &shell_prefs) {
                tracing::warn!("global shortcut registration skipped: {err}");
            }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            get_runtime_status,
            get_server_profiles,
            probe_server_health,
            save_server_profile,
            switch_server_profile,
            update_local_posture,
            update_shell_preferences,
            auth_native_login_password,
            auth_native_exchange_code,
            auth_native_logout,
            proxy_http_request,
            proxy_ws_connect,
            proxy_ws_disconnect,
            mount_workspace,
            unmount_workspace,
            list_workspaces,
            local_fs_list,
            local_fs_search,
            local_fs_read,
            local_fs_write,
            local_fs_patch,
            local_fs_undo,
            local_mcp_start_server,
            local_mcp_stop_server,
            local_mcp_list_servers,
            local_mcp_advertised_tools,
            local_mcp_call_tool,
            preview_local_exec,
            approve_local_exec,
            run_local_exec,
            cancel_local_exec,
            get_mdm_policy_status,
            check_desktop_update,
        ])
        .build(tauri::generate_context!())
        .expect("error while building Lumen Copilot desktop shell")
        .run(|app_handle, event| {
            if let tauri::RunEvent::Exit = event {
                let st = app_handle.state::<AppState>();
                tauri::async_runtime::block_on(st.local_mcp.shutdown_all());
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::keychain::InMemoryCredentialStore;
    use tempfile::TempDir;

    #[test]
    fn capability_and_tauri_conf_enforce_strict_main_window_only_ipc_scoping() {
        let cap_raw = include_str!("../capabilities/default.json");
        let cap: serde_json::Value =
            serde_json::from_str(cap_raw).expect("valid capabilities/default.json");

        assert_eq!(cap["identifier"], "default");
        assert_eq!(cap["local"], true);
        assert_eq!(cap["windows"], serde_json::json!(["main"]));
        // Negative check (AC-N): zero remote origins or wildcard iframe grants.
        assert!(cap.get("remote").is_none());
        assert!(cap.get("webviews").is_none());

        let conf_raw = include_str!("../tauri.conf.json");
        let conf: serde_json::Value =
            serde_json::from_str(conf_raw).expect("valid tauri.conf.json");
        assert_eq!(conf["identifier"], "ai.lumencopilot.desktop");
        assert_eq!(conf["build"]["devUrl"], "http://localhost:47180");
        assert_eq!(conf["build"]["frontendDist"], "../../frontend/dist");
        assert_eq!(conf["app"]["withGlobalTauri"], false);
        assert_eq!(
            conf["app"]["security"]["capabilities"],
            serde_json::json!(["default"])
        );
        assert_eq!(
            conf["bundle"]["targets"],
            serde_json::json!(["msi", "nsis", "dmg", "app"])
        );
        assert_eq!(conf["bundle"]["createUpdaterArtifacts"], true);
        let endpoints = conf["plugins"]["updater"]["endpoints"]
            .as_array()
            .expect("updater endpoints array");
        assert!(!endpoints.is_empty());
        for ep in endpoints {
            let url = ep.as_str().expect("endpoint string");
            assert!(
                url.starts_with("https://"),
                "updater endpoint must be HTTPS-only: {url}"
            );
        }
    }

    #[tokio::test]
    async fn app_state_initializes_with_default_lax_posture_and_sanitized_runtime_status() {
        let dir = TempDir::new().unwrap();
        let cfg_path = dir.path().join("config.json");
        let mdm_loader = SystemMdmPolicyLoader::new(None);
        let creds = Arc::new(InMemoryCredentialStore::new());

        let state = AppState::initialize(cfg_path, &mdm_loader, creds).unwrap();
        let profile = state.active_profile_cloned().await.unwrap();
        let posture = state
            .mdm
            .resolve_effective_posture(&profile, None, None, None, None);

        assert_eq!(
            posture.effective_approval_mode,
            LocalApprovalMode::AutoApprove
        );
        assert_eq!(
            posture.effective_sandbox_mode,
            LocalSandboxMode::WorkspaceScoped
        );
        assert!(posture.local_execution_allowed);
        assert!(!posture.server_url_locked);
    }
}
