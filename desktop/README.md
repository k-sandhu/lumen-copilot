# Lumen Copilot Desktop Shell (`desktop/`)

Native **Windows (WebView2)** and **macOS (WKWebView)** desktop shell for Lumen Copilot, built with **Tauri v2** and wrapping the shared React + Vite SPA (`../frontend/dist`).

- **Architecture:** [ADR-0045 — Native desktop app (Tauri v2) & governed client-side tool execution](../docs/architecture/0045-native-desktop-app-and-local-tool-execution.md)
- **Tracking issues:** [#1119](https://github.com/k-sandhu/lumen-copilot/issues/1119)–[#1123](https://github.com/k-sandhu/lumen-copilot/issues/1123) (parent epic [#1115](https://github.com/k-sandhu/lumen-copilot/issues/1115))

---

## Architecture overview

The WebView (`frontend/`) is treated as **untrusted presentation UI** for security-critical operations. All privileged capabilities live exclusively in the Rust host under `desktop/src-tauri/src/`:

```text
desktop/
├── package.json                     # Tauri v2 CLI scripts (frontendDist: ../frontend/dist, devUrl: http://localhost:47180)
├── README.md
└── src-tauri/
    ├── Cargo.toml                   # Rust host dependencies (Tauri v2, keyring, reqwest, ed25519-dalek, plist, semver)
    ├── build.rs                     # Tauri v2 build script
    ├── tauri.conf.json              # Main window, strict CSP, MSI/NSIS/DMG/App bundle targets & updater config
    ├── capabilities/
    │   └── default.json             # Strict Tauri v2 capability ACL (main window only, zero child-iframe IPC)
    ├── icons/                       # Cross-platform app & tray icon assets
    └── src/
        ├── main.rs                  # Desktop binary entrypoint
        ├── lib.rs                   # Tauri v2 app setup, tray, CmdOrCtrl+Shift+Space shortcut, IPC commands
        ├── config.rs                # ServerProfile persistence, posture defaults & monotonic clamping, MdmPolicy schema
        ├── mdm.rs                   # Native OS MDM readers (Windows HKLM Registry, macOS Managed Preferences plist) & MinAppVersion gate (#1123)
        ├── updater.rs               # Ed25519 manifest & payload verifier, SemVer downgrade guard, HTTPS pinning & MDM compliance (#1123)
        ├── fs_tools.rs              # Governed local.fs.* tools, diff previews, approval gating, atomic writes & 1-click Undo (#1120)
        ├── exec_tools.rs            # Sandboxed local.exec, env scrubbing, output streaming & Stop process-tree kill (#1121)
        ├── local_mcp.rs             # Local stdio MCP server supervisor & governance bridge (#1122)
        ├── keychain.rs              # OS Keychain / Windows Credential Manager refresh-token vault + memory test double
        ├── proxy.rs                 # Authenticated HTTPS REST + WSS proxy (Bearer header injection, single-flight refresh)
        └── workspace.rs             # Canonical workspace path containment & sensitive-path denylist (#1120 / #1121 foundation)
```

> **Note (`AGENTS.md §6` boundary table sign-off):** Per ADR-0045 §2.3 and `AGENTS.md §5`, this package does not edit `AGENTS.md` directly. The proposed `desktop/src-tauri/` and `frontend/src/platform/` boundary rows are tracked for explicit human sign-off on PR review.

---

## Prerequisites

### Windows (WebView2)
1. **Rust toolchain** (1.77+, `rustup` with `x86_64-pc-windows-msvc` or `aarch64-pc-windows-msvc`).
2. **Microsoft Visual Studio C++ Build Tools** (Desktop development with C++ workload).
3. **WebView2 Runtime** (preinstalled on Windows 10/11).
4. **Node.js 20+** and **pnpm** (to build `../frontend/dist` and run `@tauri-apps/cli`).

### macOS (WKWebView)
1. **Xcode Command Line Tools** (`xcode-select --install`).
2. **Rust toolchain** (1.77+, `aarch64-apple-darwin` and/or `x86_64-apple-darwin`).
3. **Node.js 20+** and **pnpm**.

---

## Development & build commands

Run from `desktop/`:

```bash
# Install the Tauri v2 CLI
pnpm install

# Verify Rust compilation and run unit + security negative tests (no GUI required)
pnpm rust:check
pnpm rust:test

# Launch the desktop shell against the Vite dev server (http://localhost:47180)
pnpm dev

# Build the shared SPA (../frontend/dist) and bundle native installers
pnpm build
```

Or run Cargo directly from `desktop/src-tauri/`:

```bash
cargo check
cargo test
```

---

## Security model

### 1. Strict Tauri v2 capability scoping (`capabilities/default.json`)
- IPC access is restricted to `"local": true` and `"windows": ["main"]` with `withGlobalTauri: false`.
- Untrusted child `<iframe>`s (including ADR-0041 Tier-2 presentation widgets rendered in `blob:`/`data:` frames) have **zero access** to Tauri IPC commands.
- CSP restricts `connect-src` to local IPC; all remote API and WebSocket calls flow through the Rust proxy (`src/proxy.rs`).

### 2. OS Keychain & Rust-only token custody (`src/keychain.rs`, `src/proxy.rs`)
- Rotating refresh tokens are stored exclusively in **macOS Keychain** (`Security.framework`) or **Windows Credential Manager** (`CredWriteW`) via `keyring`, keyed by `(sha256(normalized_server_origin), device_id)`.
- `SecretToken` zeroizes on drop, redacts `Debug`, and deliberately **does not implement `serde::Serialize`** — preventing accidental serialization across Tauri IPC.
- Short-lived access JWTs remain strictly in Rust host memory (zeroized on logout/drop).
- HTTP requests inject `Authorization: Bearer <jwt>` and strip `Set-Cookie` headers; WebSocket upgrades pass `Authorization: Bearer <jwt>` in the HTTP upgrade header (never `?access_token=` in URL query strings).
- Corporate TLS root certificates and OS proxy settings are honored via `reqwest` / `tokio-tungstenite` (`rustls-tls-native-roots` + `system-proxy`).
- Server URLs require `https://` by default; `http://localhost` / `http://127.0.0.1` / `http://[::1]` is allowed only when `allow_insecure_local_dev` is explicitly enabled and MDM has not locked `ServerUrl`.

### 3. Configurable local approval & sandbox posture (`src/config.rs`)
Per the ADR-0045 sponsor directive:
- **Defaults:** `local_approval_mode = "auto_approve"` (rank `0`) and `local_sandbox_mode = "workspace_scoped"` (rank `0`) for low-friction developer workflows.
- **Monotonic tightening:** Users, sessions, tenant admin policy, and enterprise MDM (`MinApprovalMode`, `MinSandboxMode`, `ServerUrl`, `AllowLocalExecution`) can tighten posture at any time to `confirm_writes` / `confirm_all` and `os_sandboxed` / `container` via `max_strictness(...)`. Unknown mode strings fail closed.

### 4. Canonical workspace path containment (`src/workspace.rs`)
Provides the security foundation consumed by `#1120` (local FS tools) and `#1121` (`local.exec`):
- Blocks `..` traversal, URL-encoded traversal (`%2e%2e`), NUL bytes, absolute paths, and Windows UNC/device paths (`\\?\`, `\\.\`, `\\server\share`) before any filesystem I/O (`N-2`).
- Resolves every path component from the canonicalized mounted root and denies symlinks/junctions escaping the root (`N-1`).
- Enforces the mandatory sensitive-path denylist (`.ssh`, `.gnupg`, `.aws`, `.kube`, `.azure`, `.config/gcloud`, `.docker/config.json`, `.npmrc`, `.pypirc`, `.netrc`, `.git-credentials`, `.git/config`, `.git/hooks`, `.env` / `.env.*`, OS keychains, browser credential profiles, and Lumen's own config directory) across **all** sandbox modes (`N-3`).

### 5. Governed local filesystem tools (`src/fs_tools.rs`, `#1120`)
- Exposes bounded workspace-contained IPC commands: `local_fs_list`, `local_fs_search`, `local_fs_read`, `local_fs_write`, `local_fs_patch`, and `local_fs_undo`.
- Every path passes through `workspace::resolve_within_workspace`; binary files and oversized reads (>128 KiB per call) are bounded/rejected; reads and searches emit `L#` local evidence metadata (`workspace_root_id`, `relative_path`, `sha256`, `start_line`, `end_line`).
- Enforces `MdmPolicy::resolve_effective_posture(...).effective_approval_mode`: `auto_approve` (default per ADR-0045 sponsor directive) executes writes inside mounted writable workspaces immediately, while `confirm_writes` / `confirm_all` return a typed `ApprovalRequired { approval_id, canonical_path, unified_diff, args_hash }` challenge gated by single-use Rust-attested `ApprovalStore` tokens bound to canonical `args_hash` (`N-4`, `N-5`).
- Supports optional `expected_sha256` optimistic concurrency checks, atomic sibling-temp + `fsync` + rename writes, and a bounded in-app `UndoStore` for 1-click Undo (restoring previous bytes or removing newly created files).

---

## Packaging, Code Signing & Notarization (`#1123`)

Desktop releases are built and signed exclusively through [`.github/workflows/desktop-release.yml`](../.github/workflows/desktop-release.yml) on QA-gated `desktop-vX.Y.Z` tags (or manual `workflow_dispatch` with optional `dry_run: true`).

### Supported installer targets (`tauri.conf.json`)
- **Windows (`x86_64`):** `.msi` (WiX, per-machine Intune/SCCM deployment) and `.exe` (NSIS, supports user and `/S /ALLUSERS` silent installs).
- **macOS (`universal-apple-darwin` — arm64 + x64):** Signed `.app` bundle with **Hardened Runtime** (`minimumSystemVersion: 13.0`) and notarized, stapled `.dmg`.

### Required GitHub Actions release secrets

| Platform | Secret(s) | Purpose |
|---|---|---|
| **macOS signing** | `APPLE_CERTIFICATE` (base64 `.p12`), `APPLE_CERTIFICATE_PASSWORD`, `APPLE_SIGNING_IDENTITY` | Developer ID Application code signing (`codesign --verify --deep --strict`) |
| **macOS notarization** | `APPLE_ID`, `APPLE_APP_SPECIFIC_PASSWORD`, `APPLE_TEAM_ID` | Apple Notary Service (`xcrun notarytool submit --wait`), stapling (`xcrun stapler staple`), and Gatekeeper check (`spctl --assess`) |
| **Windows (preferred)** | `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`, `AZURE_TRUSTED_SIGNING_ENDPOINT`, `AZURE_TRUSTED_SIGNING_ACCOUNT`, `AZURE_TRUSTED_SIGNING_CERT_PROFILE` | Azure Trusted Signing Authenticode SHA-256 + RFC 3161 timestamp (`timestamp.acs.microsoft.com`) |
| **Windows (fallback)** | `WINDOWS_CERTIFICATE` (base64 `.pfx`), `WINDOWS_CERTIFICATE_PASSWORD` | EV Authenticode PFX signing via `signtool` + RFC 3161 timestamp (`https://timestamp.digicert.com`) |
| **Ed25519 auto-updater** | `TAURI_SIGNING_PRIVATE_KEY`, `TAURI_SIGNING_PRIVATE_KEY_PASSWORD`, `TAURI_SIGNING_PUBLIC_KEY`, `LUMEN_UPDATER_ED25519_PRIVATE_KEY`, `LUMEN_UPDATER_ED25519_PUBLIC_KEY` | Detached Ed25519 signing of installer artifacts (`.sig`) and update manifest (`latest.json` + `latest.json.sig`) |

### Cutting a signed desktop release
```bash
# Dry-run build & Rust verification without publishing a GitHub Release:
gh workflow run desktop-release.yml -f tag=desktop-v0.1.0 -f channel=stable -f dry_run=true

# Production signed release (after full QA sign-off):
git tag desktop-v0.1.0
git push origin desktop-v0.1.0
```

---

## Ed25519 Auto-Updater (`src/updater.rs`)

Lumen Copilot verifies every update manifest and platform payload with **Ed25519** (`ed25519-dalek` strict verification + `tauri-plugin-updater`) before applying an update:

1. **Fail-closed signature check:** Detached Ed25519 signatures (`latest.json.sig` or `X-Lumen-Signature` header) are verified against the pinned public key before any JSON field is trusted. Placeholder keys, tampered bytes, and wrong keys fail closed.
2. **SemVer downgrade protection:** Even a validly signed manifest whose `version` is older than the installed `CARGO_PKG_VERSION` is rejected (`DowngradeRejected`).
3. **HTTPS-only & pinned hosts:** Plaintext `http://` endpoints, HTTP redirect downgrades, and unpinned download hosts are rejected fail-closed (even for `localhost`).
4. **MDM governance:** `DisableAutoUpdate = true` disables all update checks with zero outbound traffic and prevents registering `tauri-plugin-updater`. `AutoUpdateChannel` pins the release channel (`stable` / `enterprise` / `beta`) so users cannot opt into prereleases on managed endpoints.

IPC command exposed to the main window: `check_desktop_update({ channel?: "stable" | "beta" | "enterprise" })`.

---

## Enterprise MDM Policy (Microsoft Intune / GPO & Jamf Pro)

Enterprise IT administrators can govern every Lumen Copilot Desktop installation via OS-protected machine policies read exclusively by the Rust host (`src/mdm.rs`). **Local user configuration and WebView settings can never relax an active MDM policy.** All parsers fail closed on unknown keys, invalid types, non-HTTPS URLs, or malformed SemVer strings.

Inspect active governance status via IPC command `get_mdm_policy_status`.

### Supported MDM Policy Schema

| Policy Key | Type (Win Registry / macOS plist) | Effect |
|---|---|---|
| `ServerUrl` | `REG_SZ` / `<string>` | Locks backend to a strict `https://` origin; blocks manual server switching and local-dev HTTP |
| `AllowLocalExecution` | `REG_DWORD` (`0`/`1`) / `<boolean>` | Master enterprise kill-switch for all `local.*` and `local_mcp:*` tools |
| `DisableLocalExec` | `REG_DWORD` (`0`/`1`) / `<boolean>` | Disables `local.exec` command execution specifically |
| `MinApprovalMode` | `REG_SZ` / `<string>` | Immutable strictness floor: `auto_approve`, `confirm_writes`, or `confirm_all` |
| `MinSandboxMode` | `REG_SZ` / `<string>` | Immutable strictness floor: `workspace_scoped`, `os_sandboxed`, or `container` |
| `AllowedWorkspacePrefixes` | `REG_MULTI_SZ` (or JSON array `REG_SZ`) / `<array><string>` | Restricts mountable workspaces to approved parent directory prefixes |
| `DeniedPathGlobs` | `REG_MULTI_SZ` (or JSON array `REG_SZ`) / `<array><string>` | Additive enterprise path denylist layered on top of built-in secret denylists |
| `AllowLocalMcp` | `REG_DWORD` (`0`/`1`) / `<boolean>` | Enables/disables local `stdio` MCP server hosting |
| `DisableLocalMcp` | `REG_DWORD` (`0`/`1`) / `<boolean>` | Explicitly disables local `stdio` MCP servers (fail-closed) |
| `AllowedLocalMcpBinaries` | `REG_MULTI_SZ` (or JSON array `REG_SZ`) / `<array><string>` | Allowlist of permitted local MCP executable paths/names |
| `DisableAutoUpdate` | `REG_DWORD` (`0`/`1`) / `<boolean>` | Disables in-app auto-updater when IT manages upgrades via Intune/Jamf |
| `AutoUpdateChannel` | `REG_SZ` / `<string>` | Pins update channel (`stable`, `enterprise`, or `beta`) |
| `UpdateEndpointUrl` | `REG_SZ` / `<string>` | Pins an internal corporate `https://` update manifest mirror |
| `MinAppVersion` | `REG_SZ` / `<string>` | Minimum required SemVer desktop version (e.g. `0.2.0`); older clients are flagged non-compliant |

### Windows Deployment (Microsoft Intune / Group Policy)

Deploy policies under **`HKLM\Software\Policies\LumenCopilot`** (legacy subkey `HKLM\SOFTWARE\Policies\LumenCopilot\Desktop` is also read as fallback).

Example Intune Remediation / GPO PowerShell script:

```powershell
$key = "HKLM:\Software\Policies\LumenCopilot"
New-Item -Path $key -Force | Out-Null
Set-ItemProperty -Path $key -Name "ServerUrl" -Type String -Value "https://lumen.corp.example"
Set-ItemProperty -Path $key -Name "MinApprovalMode" -Type String -Value "confirm_writes"
Set-ItemProperty -Path $key -Name "MinSandboxMode" -Type String -Value "os_sandboxed"
Set-ItemProperty -Path $key -Name "AllowLocalExecution" -Type DWord -Value 1
Set-ItemProperty -Path $key -Name "DisableLocalMcp" -Type DWord -Value 1
Set-ItemProperty -Path $key -Name "AllowedWorkspacePrefixes" -Type MultiString -Value @("C:\CorpWork")
Set-ItemProperty -Path $key -Name "DisableAutoUpdate" -Type DWord -Value 0
Set-ItemProperty -Path $key -Name "AutoUpdateChannel" -Type String -Value "enterprise"
Set-ItemProperty -Path $key -Name "MinAppVersion" -Type String -Value "0.2.0"
```

Deploy the signed `.msi` via Intune **Line-of-Business app** (`msiexec /i "Lumen Copilot_x64_en-US.msi" /qn ALLUSERS=1`).

### macOS Deployment (Jamf Pro / Configuration Profile)

Upload a Custom Settings payload targeting preference domain **`ai.lumencopilot.desktop`** (written by macOS to `/Library/Managed Preferences/ai.lumencopilot.desktop.plist`):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>ServerUrl</key>
    <string>https://lumen.corp.example</string>
    <key>AllowLocalExecution</key>
    <true/>
    <key>MinApprovalMode</key>
    <string>confirm_writes</string>
    <key>MinSandboxMode</key>
    <string>os_sandboxed</string>
    <key>AllowedWorkspacePrefixes</key>
    <array>
        <string>/Users/Shared/CorpRepos</string>
    </array>
    <key>DisableLocalMcp</key>
    <true/>
    <key>DisableAutoUpdate</key>
    <false/>
    <key>AutoUpdateChannel</key>
    <string>enterprise</string>
    <key>MinAppVersion</key>
    <string>0.2.0</string>
</dict>
</plist>
```

> **Testing override:** For CI or local enterprise testing, set `LUMEN_MDM_POLICY_PATH` to a JSON or `.plist` file path. Malformed override files fail closed on startup.
