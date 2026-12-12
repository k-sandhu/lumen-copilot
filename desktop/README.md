# Lumen Copilot Desktop Shell (`desktop/`)

Native **Windows (WebView2)** and **macOS (WKWebView)** desktop shell for Lumen Copilot, built with **Tauri v2** and wrapping the shared React + Vite SPA (`../frontend/dist`).

- **Architecture:** [ADR-0045 — Native desktop app (Tauri v2) & governed client-side tool execution](../docs/architecture/0045-native-desktop-app-and-local-tool-execution.md)
- **Tracking issue:** [#1119](https://github.com/k-sandhu/lumen-copilot/issues/1119) (parent epic [#1115](https://github.com/k-sandhu/lumen-copilot/issues/1115))

---

## Architecture overview

The WebView (`frontend/`) is treated as **untrusted presentation UI** for security-critical operations. All privileged capabilities live exclusively in the Rust host under `desktop/src-tauri/src/`:

```text
desktop/
├── package.json                     # Tauri v2 CLI scripts (frontendDist: ../frontend/dist, devUrl: http://localhost:47180)
├── README.md
└── src-tauri/
    ├── Cargo.toml                   # Rust host dependencies (Tauri v2, keyring, reqwest, tokio-tungstenite)
    ├── build.rs                     # Tauri v2 build script
    ├── tauri.conf.json              # Main window, strict CSP, bundle & build wiring
    ├── capabilities/
    │   └── default.json             # Strict Tauri v2 capability ACL (main window only, zero child-iframe IPC)
    ├── icons/                       # Cross-platform app & tray icon assets
    └── src/
        ├── main.rs                  # Desktop binary entrypoint
        ├── lib.rs                   # Tauri v2 app setup, system tray, CmdOrCtrl+Shift+Space shortcut, IPC commands
        ├── config.rs                # ServerProfile persistence, posture defaults & monotonic clamping, MDM override seam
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
