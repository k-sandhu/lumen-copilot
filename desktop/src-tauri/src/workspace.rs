//! Canonical workspace path containment and mandatory sensitive-path denylist
//! (ADR-0045 §6.1, §8, §10 — foundation for `#1120` local FS tools & `#1121` `local.exec`).
//!
//! Enforces three fail-closed security invariants in ALL sandbox modes:
//! - **N-2 (`path_traversal`):** Rejects `..`, URL-encoded traversal (`%2e%2e`), NUL bytes,
//!   absolute paths, Windows drive-relative paths, and UNC/device paths (`\\?\`, `\\.\`,
//!   `\\server\share`) before performing any filesystem I/O.
//! - **N-1 (`workspace_escape`):** Resolves every component against the canonicalized
//!   mounted root, rejecting symlinks / NTFS junctions / reparse points whose target leaves
//!   the mounted workspace root (or cannot be resolved inside it).
//! - **N-3 (`sensitive_path_denied`):** Blocks credential stores (`~/.ssh`, `~/.aws`,
//!   `~/.gnupg`, `~/.kube`, `~/.azure`, `~/.config/gcloud`, `.docker/config.json`, `.npmrc`,
//!   `.pypirc`, `.netrc`, `.git-credentials`, `.git/config`, `.git/hooks`), `.env*` files
//!   (unless explicitly opted in per workspace), OS keychains, browser credential profiles,
//!   Lumen's own config/undo directory, and enterprise MDM `DeniedPathGlobs`.

use std::fs;
use std::path::{Component, Path, PathBuf};

use serde::Serialize;
use thiserror::Error;

/// Typed containment errors matching ADR-0045 §10 negative-test error codes.
#[derive(Debug, Error, PartialEq, Eq)]
pub enum WorkspaceError {
    #[error("path_traversal: {0}")]
    PathTraversal(String),
    #[error("workspace_escape: {0}")]
    WorkspaceEscape(String),
    #[error("sensitive_path_denied: {0}")]
    SensitivePathDenied(String),
    #[error("read_only_workspace: {0}")]
    ReadOnlyWorkspace(String),
    #[error("invalid_workspace_root: {0}")]
    InvalidRoot(String),
    #[error("workspace I/O error: {0}")]
    Io(String),
}

impl WorkspaceError {
    pub const fn code(&self) -> &'static str {
        match self {
            Self::PathTraversal(_) => "path_traversal",
            Self::WorkspaceEscape(_) => "workspace_escape",
            Self::SensitivePathDenied(_) => "sensitive_path_denied",
            Self::ReadOnlyWorkspace(_) => "read_only_workspace",
            Self::InvalidRoot(_) => "invalid_workspace_root",
            Self::Io(_) => "io_error",
        }
    }
}

/// Per-call options controlling containment checks.
#[derive(Debug, Clone, Default)]
pub struct PathCheckOptions {
    /// Whether the mounted workspace is read-only.
    pub workspace_read_only: bool,
    /// Whether the caller intends to write/mutate the target path.
    pub require_writable: bool,
    /// Explicit per-workspace opt-in for `.env` / `.env.*` access (default `false`).
    pub allow_dotenv: bool,
    /// Optional Lumen app-data/config directory to unconditionally protect against tampering.
    pub app_data_dir: Option<PathBuf>,
    /// Additive enterprise MDM denied path patterns (e.g. `secrets/*`, `*.pem`).
    pub extra_denied_globs: Vec<String>,
}

/// Verified path guaranteed to reside inside the mounted workspace root and outside
/// all sensitive-path denylists.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ResolvedWorkspacePath {
    pub canonical_root: PathBuf,
    pub resolved_path: PathBuf,
    pub relative_posix_path: String,
    pub exists: bool,
}

/// Resolves and validates `candidate` relative to `workspace_root`.
///
/// Supports both existing targets (for reads/exec cwd) and not-yet-created leaf targets
/// (for `local.fs.write` inside an existing or nested subdirectory), while ensuring every
/// existing ancestor and symlink stays strictly inside `workspace_root`.
pub fn resolve_within_workspace(
    workspace_root: &Path,
    candidate: &str,
    options: &PathCheckOptions,
) -> Result<ResolvedWorkspacePath, WorkspaceError> {
    if options.require_writable && options.workspace_read_only {
        return Err(WorkspaceError::ReadOnlyWorkspace(
            "mounted workspace is read-only".to_string(),
        ));
    }

    // Step 1 (N-2): Pure lexical validation BEFORE any filesystem I/O.
    let rel_components = validate_and_split_relative_path(candidate)?;

    // Step 2: Canonicalize the mounted workspace root and verify it is a real directory.
    let canonical_root = canonicalize_normalized(workspace_root)
        .map_err(|e| WorkspaceError::InvalidRoot(format!("root cannot be resolved: {e}")))?;
    let root_meta = fs::metadata(&canonical_root)
        .map_err(|e| WorkspaceError::InvalidRoot(format!("root metadata unavailable: {e}")))?;
    if !root_meta.is_dir() {
        return Err(WorkspaceError::InvalidRoot(
            "workspace root must be an existing directory".to_string(),
        ));
    }

    // Step 3 (N-1): Walk component-by-component, checking symlinks & Windows reparse points.
    let mut current = canonical_root.clone();
    let mut non_existent_tail = false;

    for seg in &rel_components {
        current.push(seg);

        if non_existent_tail {
            continue;
        }

        match fs::symlink_metadata(&current) {
            Ok(meta) => {
                if is_symlink_or_reparse_point(&meta) {
                    // Resolve the symlink/junction target and enforce strict containment.
                    let target = canonicalize_normalized(&current).map_err(|_| {
                        WorkspaceError::WorkspaceEscape(format!(
                            "dangling or unresolvable symlink/junction at '{seg}'"
                        ))
                    })?;
                    if !path_is_within(&target, &canonical_root) {
                        return Err(WorkspaceError::WorkspaceEscape(format!(
                            "symlink/junction '{seg}' escapes mounted workspace root"
                        )));
                    }
                    // Continue traversal from the verified canonical target so subsequent
                    // checks see the real underlying path (including denylist checks!).
                    current = target;
                }
            }
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                non_existent_tail = true;
            }
            Err(err) => {
                return Err(WorkspaceError::Io(err.to_string()));
            }
        }
    }

    let exists = !non_existent_tail;
    let resolved_path = if exists {
        let canon = canonicalize_normalized(&current).map_err(|e| {
            WorkspaceError::WorkspaceEscape(format!("failed to canonicalize resolved path: {e}"))
        })?;
        if !path_is_within(&canon, &canonical_root) {
            return Err(WorkspaceError::WorkspaceEscape(
                "resolved path escapes mounted workspace root".to_string(),
            ));
        }
        canon
    } else {
        if !path_is_within(&current, &canonical_root) {
            return Err(WorkspaceError::WorkspaceEscape(
                "target path escapes mounted workspace root".to_string(),
            ));
        }
        current
    };

    let relative_posix_path = rel_components.join("/");

    // Step 4 (N-3): Enforce mandatory sensitive-path denylist on BOTH the relative path
    // and the resolved canonical path (so mounting $HOME still denies ~/.ssh, ~/.aws, etc.).
    check_sensitive_path(&relative_posix_path, &resolved_path, options)?;

    Ok(ResolvedWorkspacePath {
        canonical_root,
        resolved_path,
        relative_posix_path,
        exists,
    })
}

/// Validates that a workspace root itself is safe to mount (exists, is a directory,
/// is not a blocked sensitive directory, and complies with MDM `AllowedWorkspacePrefixes`).
pub fn validate_workspace_root_for_mount(
    root: &Path,
    allowed_prefixes: &[PathBuf],
    app_data_dir: Option<&Path>,
) -> Result<PathBuf, WorkspaceError> {
    let raw_str = root.to_string_lossy();
    if raw_str.starts_with(r"\\?\")
        || raw_str.starts_with(r"\\.\")
        || raw_str.starts_with(r"\\")
        || raw_str.contains('\0')
    {
        return Err(WorkspaceError::PathTraversal(
            "UNC/device paths cannot be mounted as workspaces".to_string(),
        ));
    }

    let canonical = canonicalize_normalized(root)
        .map_err(|e| WorkspaceError::InvalidRoot(format!("cannot canonicalize root: {e}")))?;
    let meta = fs::metadata(&canonical)
        .map_err(|e| WorkspaceError::InvalidRoot(format!("cannot stat root: {e}")))?;
    if !meta.is_dir() {
        return Err(WorkspaceError::InvalidRoot(
            "workspace root must be a directory".to_string(),
        ));
    }

    let opts = PathCheckOptions {
        app_data_dir: app_data_dir.map(Path::to_path_buf),
        ..Default::default()
    };
    check_sensitive_path("", &canonical, &opts)?;

    if !allowed_prefixes.is_empty() {
        let permitted = allowed_prefixes.iter().any(|prefix| {
            canonicalize_normalized(prefix)
                .map(|canon_prefix| path_is_within(&canonical, &canon_prefix))
                .unwrap_or(false)
        });
        if !permitted {
            return Err(WorkspaceError::WorkspaceEscape(
                "workspace root is outside enterprise MDM AllowedWorkspacePrefixes".to_string(),
            ));
        }
    }

    Ok(canonical)
}

/// Lexically validates a candidate path relative to a workspace root before any disk I/O.
fn validate_and_split_relative_path(candidate: &str) -> Result<Vec<String>, WorkspaceError> {
    if candidate.contains('\0') {
        return Err(WorkspaceError::PathTraversal(
            "NUL byte in path is forbidden".to_string(),
        ));
    }

    let trimmed = candidate.trim();
    if trimmed.is_empty() {
        return Err(WorkspaceError::PathTraversal(
            "path must not be empty".to_string(),
        ));
    }

    // Reject URL-encoded traversal sequences (`%2e%2e`, `%2f`, `%5c`, etc.) per ADR-0045 N-2.
    let lower = trimmed.to_ascii_lowercase();
    if lower.contains("%2e")
        || lower.contains("%2f")
        || lower.contains("%5c")
        || lower.contains("%00")
    {
        return Err(WorkspaceError::PathTraversal(
            "percent-encoded path traversal characters are forbidden".to_string(),
        ));
    }

    // Reject Windows UNC, extended-length, and device prefixes (`\\?\`, `\\.\`, `\\server\share`, `//`).
    if trimmed.starts_with(r"\\") || trimmed.starts_with("//") {
        return Err(WorkspaceError::PathTraversal(
            "UNC and device paths are forbidden".to_string(),
        ));
    }

    // Reject POSIX absolute paths (`/etc/passwd`) and Windows root/drive paths (`\foo`, `C:\foo`, `C:foo`).
    if trimmed.starts_with('/') || trimmed.starts_with('\\') {
        return Err(WorkspaceError::PathTraversal(
            "absolute paths are forbidden; paths must be relative to workspace root".to_string(),
        ));
    }
    let bytes = trimmed.as_bytes();
    if bytes.len() >= 2 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' {
        return Err(WorkspaceError::PathTraversal(
            "Windows drive-prefixed paths are forbidden".to_string(),
        ));
    }

    // Normalize backslashes to forward slashes for uniform cross-platform inspection.
    let unified = trimmed.replace('\\', "/");
    let mut parts = Vec::new();
    for raw_seg in unified.split('/') {
        if raw_seg.is_empty() || raw_seg == "." {
            continue;
        }
        if raw_seg == ".." {
            return Err(WorkspaceError::PathTraversal(
                "parent-directory traversal ('..') is forbidden".to_string(),
            ));
        }
        // Reject Windows NTFS Alternate Data Streams (`file.txt:stream`).
        if raw_seg.contains(':') {
            return Err(WorkspaceError::PathTraversal(
                "colon / alternate data stream syntax is forbidden".to_string(),
            ));
        }
        parts.push(raw_seg.to_string());
    }

    // Also cross-check with `std::path::Path::components()` as defense-in-depth.
    for comp in Path::new(trimmed).components() {
        match comp {
            Component::Prefix(_) | Component::RootDir | Component::ParentDir => {
                return Err(WorkspaceError::PathTraversal(
                    "illegal path component detected".to_string(),
                ));
            }
            Component::CurDir | Component::Normal(_) => {}
        }
    }

    Ok(parts)
}

/// Checks whether a path violates the mandatory ADR-0045 §6.1 sensitive-path denylist
/// or additive MDM `DeniedPathGlobs`.
fn check_sensitive_path(
    relative_posix: &str,
    resolved_abs: &Path,
    options: &PathCheckOptions,
) -> Result<(), WorkspaceError> {
    // Protect Lumen's own config/undo directory from agent tampering.
    if let Some(ref app_dir) = options.app_data_dir {
        if let Ok(canon_app_dir) = canonicalize_normalized(app_dir) {
            if path_is_within(resolved_abs, &canon_app_dir) {
                return Err(WorkspaceError::SensitivePathDenied(
                    "access to Lumen application config/undo directory is forbidden".to_string(),
                ));
            }
        }
    }

    let abs_posix = to_normalized_posix_lower(resolved_abs);
    let rel_lower = relative_posix.to_ascii_lowercase();

    for candidate in [abs_posix.as_str(), rel_lower.as_str()] {
        if candidate.is_empty() {
            continue;
        }
        if let Some(reason) = match_builtin_sensitive_path(candidate, options.allow_dotenv) {
            return Err(WorkspaceError::SensitivePathDenied(reason.to_string()));
        }
        for glob in &options.extra_denied_globs {
            let pattern = glob.trim().replace('\\', "/").to_ascii_lowercase();
            if !pattern.is_empty() && simple_glob_matches(&pattern, candidate) {
                return Err(WorkspaceError::SensitivePathDenied(format!(
                    "path matched enterprise MDM denied glob '{glob}'"
                )));
            }
        }
    }

    Ok(())
}

/// Matches a normalized lowercase forward-slash path against ADR-0045 §6.1 mandatory denylist.
fn match_builtin_sensitive_path(path: &str, allow_dotenv: bool) -> Option<&'static str> {
    let segs: Vec<&str> = path.split('/').filter(|s| !s.is_empty()).collect();

    // Directory / single-segment sensitive stores anywhere in path.
    const DENIED_DIR_SEGMENTS: &[(&str, &str)] = &[
        (".ssh", "SSH credential store (.ssh) is denied"),
        (".gnupg", "GPG keyring (.gnupg) is denied"),
        (".aws", "AWS credential store (.aws) is denied"),
        (".kube", "Kubernetes config store (.kube) is denied"),
        (".azure", "Azure credential store (.azure) is denied"),
        (
            ".lumen-copilot",
            "Lumen desktop config/undo directory (.lumen-copilot) is denied",
        ),
    ];

    for seg in &segs {
        for (blocked, reason) in DENIED_DIR_SEGMENTS {
            if seg == blocked {
                return Some(reason);
            }
        }
    }

    // Exact sensitive filenames anywhere in path.
    const DENIED_FILENAMES: &[(&str, &str)] = &[
        (".npmrc", "npm auth file (.npmrc) is denied"),
        (".pypirc", "PyPI auth file (.pypirc) is denied"),
        (".netrc", "netrc credential file (.netrc) is denied"),
        (
            ".git-credentials",
            "Git credential file (.git-credentials) is denied",
        ),
    ];

    if let Some(&filename) = segs.last() {
        for (blocked, reason) in DENIED_FILENAMES {
            if filename == *blocked {
                return Some(reason);
            }
        }
        // `.env` and `.env.*` blocked by default unless explicitly opted in per workspace.
        if !allow_dotenv && (filename == ".env" || filename.starts_with(".env.")) {
            return Some("environment secrets file (.env*) is denied by default");
        }
    }

    // Multi-segment sensitive path sub-sequences.
    const DENIED_SUBSEQUENCES: &[(&[&str], &str)] = &[
        (
            &[".config", "gcloud"],
            "Google Cloud config store is denied",
        ),
        (
            &[".docker", "config.json"],
            "Docker credential store is denied",
        ),
        (
            &[".git", "config"],
            "Git repository config (.git/config) is denied",
        ),
        (
            &[".git", "hooks"],
            "Git hooks directory (.git/hooks) is denied",
        ),
        (&["library", "keychains"], "macOS Keychain store is denied"),
        (
            &["microsoft", "protect"],
            "Windows DPAPI Protect store is denied",
        ),
        (
            &["google", "chrome", "user data"],
            "Chrome browser profile is denied",
        ),
        (
            &["microsoft", "edge", "user data"],
            "Edge browser profile is denied",
        ),
        (
            &["mozilla", "firefox", "profiles"],
            "Firefox browser profile is denied",
        ),
        (&["safari", "cookies"], "Safari browser cookies are denied"),
    ];

    for (needle, reason) in DENIED_SUBSEQUENCES {
        if contains_segment_subsequence(&segs, needle) {
            return Some(reason);
        }
    }

    // Browser credential artifact filenames when inside browser profile paths or standalone.
    if let Some(&filename) = segs.last() {
        if matches!(filename, "login data" | "local state" | "cookies.sqlite") {
            return Some("browser credential artifact is denied");
        }
    }

    None
}

fn contains_segment_subsequence(haystack: &[&str], needle: &[&str]) -> bool {
    if needle.is_empty() || haystack.len() < needle.len() {
        return false;
    }
    haystack.windows(needle.len()).any(|w| w == needle)
}

/// Lightweight glob matcher supporting `*` and `**` for MDM `DeniedPathGlobs`.
fn simple_glob_matches(pattern: &str, text: &str) -> bool {
    // Allow unanchored segment/filename patterns like `*.pem` to match full paths.
    let effective_pattern =
        if !pattern.contains('/') && (!pattern.starts_with('*') || pattern.starts_with("*.")) {
            format!("**/{pattern}")
        } else {
            pattern.to_string()
        };

    glob_dp(effective_pattern.as_bytes(), text.as_bytes())
        || glob_dp(pattern.as_bytes(), text.as_bytes())
}

fn glob_dp(pat: &[u8], txt: &[u8]) -> bool {
    let (mut p, mut t) = (0usize, 0usize);
    let (mut star_p, mut star_t) = (None::<usize>, 0usize);

    while t < txt.len() {
        if p < pat.len() && (pat[p] == b'?' || pat[p] == txt[t]) {
            p += 1;
            t += 1;
        } else if p < pat.len() && pat[p] == b'*' {
            while p < pat.len() && pat[p] == b'*' {
                p += 1;
            }
            star_p = Some(p);
            star_t = t;
        } else if let Some(sp) = star_p {
            star_t += 1;
            t = star_t;
            p = sp;
        } else {
            return false;
        }
    }

    while p < pat.len() && pat[p] == b'*' {
        p += 1;
    }
    p == pat.len()
}

fn canonicalize_normalized(path: &Path) -> std::io::Result<PathBuf> {
    let canon = fs::canonicalize(path)?;
    Ok(strip_windows_verbatim_prefix(canon))
}

#[cfg(windows)]
fn strip_windows_verbatim_prefix(path: PathBuf) -> PathBuf {
    let s = path.to_string_lossy();
    if let Some(rest) = s.strip_prefix(r"\\?\") {
        // Keep `\\?\UNC\...` intact if it ever appears; strip standard drive verbatim `\\?\C:\...`.
        if !rest.starts_with("UNC\\") {
            return PathBuf::from(rest);
        }
    }
    path
}

#[cfg(not(windows))]
fn strip_windows_verbatim_prefix(path: PathBuf) -> PathBuf {
    path
}

fn path_is_within(candidate: &Path, root: &Path) -> bool {
    #[cfg(windows)]
    {
        // Case-insensitive component comparison on Windows filesystems.
        let cand_str = to_normalized_posix_lower(candidate);
        let root_str = to_normalized_posix_lower(root);
        let root_trimmed = root_str.trim_end_matches('/');
        cand_str == root_trimmed || cand_str.starts_with(&format!("{root_trimmed}/"))
    }
    #[cfg(not(windows))]
    {
        candidate.starts_with(root)
    }
}

fn to_normalized_posix_lower(path: &Path) -> String {
    path.to_string_lossy()
        .replace('\\', "/")
        .to_ascii_lowercase()
}

fn is_symlink_or_reparse_point(meta: &fs::Metadata) -> bool {
    if meta.file_type().is_symlink() {
        return true;
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0400;
        (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0
    }
    #[cfg(not(windows))]
    {
        false
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    #[test]
    fn allows_valid_existing_and_new_files_within_workspace() {
        let dir = TempDir::new().unwrap();
        let src_dir = dir.path().join("src");
        fs::create_dir_all(&src_dir).unwrap();
        let file = src_dir.join("main.rs");
        fs::write(&file, "fn main() {}\n").unwrap();

        let opts = PathCheckOptions::default();
        let resolved = resolve_within_workspace(dir.path(), "src/main.rs", &opts).unwrap();
        assert!(resolved.exists);
        assert_eq!(resolved.relative_posix_path, "src/main.rs");

        // Non-existent file target inside workspace (for local.fs.write).
        let new_target = resolve_within_workspace(dir.path(), "src/new_module.rs", &opts).unwrap();
        assert!(!new_target.exists);
        assert_eq!(new_target.relative_posix_path, "src/new_module.rs");
    }

    #[test]
    fn denies_path_traversal_and_absolute_and_unc_paths_n2() {
        let dir = TempDir::new().unwrap();
        let opts = PathCheckOptions::default();

        let malicious_inputs = [
            "../secret.txt",
            "src/../../etc/passwd",
            r"..\secret.txt",
            r"src\..\..\Windows\System32\drivers\etc\hosts",
            "%2e%2e/secret.txt",
            "%2E%2E%2Fsecret.txt",
            "/etc/passwd",
            r"\Windows\System32",
            r"C:\Users\alice\.ssh\id_rsa",
            "C:relative.txt",
            r"\\?\C:\Windows\win.ini",
            r"\\.\PhysicalDrive0",
            r"\\fileserver\share\secret.docx",
            "//fileserver/share/secret.docx",
            "src/file.txt:ads",
            "src/\0bad.txt",
            "   ",
        ];

        for input in malicious_inputs {
            let err = resolve_within_workspace(dir.path(), input, &opts).unwrap_err();
            assert_eq!(
                err.code(),
                "path_traversal",
                "expected path_traversal for input '{input}', got {err:?}"
            );
        }
    }

    #[test]
    fn denies_sensitive_paths_even_when_inside_mounted_root_n3() {
        let dir = TempDir::new().unwrap();
        // Simulate a user mounting a broad directory (e.g. $HOME) containing sensitive stores.
        for rel in [
            ".ssh/id_rsa",
            ".aws/credentials",
            ".gnupg/secring.gpg",
            ".kube/config",
            ".azure/accessTokens.json",
            ".config/gcloud/credentials.db",
            ".docker/config.json",
            ".npmrc",
            ".pypirc",
            ".netrc",
            ".git-credentials",
            ".git/config",
            ".git/hooks/pre-commit",
            ".env",
            ".env.local",
            ".env.production",
            ".lumen-copilot/config.json",
            "Library/Keychains/login.keychain-db",
            "AppData/Roaming/Microsoft/Protect/key",
            "AppData/Local/Google/Chrome/User Data/Default/Login Data",
        ] {
            let full = dir.path().join(rel);
            if let Some(parent) = full.parent() {
                fs::create_dir_all(parent).unwrap();
            }
            fs::write(&full, "SECRET").unwrap();

            let err = resolve_within_workspace(dir.path(), rel, &PathCheckOptions::default())
                .unwrap_err();
            assert_eq!(
                err.code(),
                "sensitive_path_denied",
                "expected sensitive_path_denied for '{rel}', got {err:?}"
            );
        }

        // Explicit per-workspace opt-in permits `.env` ONLY (not `.ssh` or `.aws`).
        let dotenv_opts = PathCheckOptions {
            allow_dotenv: true,
            ..Default::default()
        };
        assert!(resolve_within_workspace(dir.path(), ".env", &dotenv_opts).is_ok());
        assert_eq!(
            resolve_within_workspace(dir.path(), ".ssh/id_rsa", &dotenv_opts)
                .unwrap_err()
                .code(),
            "sensitive_path_denied"
        );
    }

    #[test]
    fn denies_mdm_extra_denied_globs_and_read_only_writes() {
        let dir = TempDir::new().unwrap();
        fs::write(dir.path().join("prod.pem"), "KEY").unwrap();
        fs::write(dir.path().join("README.md"), "ok").unwrap();

        let opts = PathCheckOptions {
            extra_denied_globs: vec!["*.pem".to_string()],
            ..Default::default()
        };
        assert_eq!(
            resolve_within_workspace(dir.path(), "prod.pem", &opts)
                .unwrap_err()
                .code(),
            "sensitive_path_denied"
        );

        let ro_opts = PathCheckOptions {
            workspace_read_only: true,
            require_writable: true,
            ..Default::default()
        };
        assert_eq!(
            resolve_within_workspace(dir.path(), "README.md", &ro_opts)
                .unwrap_err()
                .code(),
            "read_only_workspace"
        );
    }

    #[test]
    fn denies_symlink_or_junction_escape_outside_workspace_n1() {
        let workspace_dir = TempDir::new().unwrap();
        let outside_dir = TempDir::new().unwrap();
        fs::write(outside_dir.path().join("outside_secret.txt"), "TOP SECRET").unwrap();

        let link_path = workspace_dir.path().join("escape_link");

        // Create a real OS link pointing outside the mounted workspace root.
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(outside_dir.path(), &link_path).unwrap();
        }
        #[cfg(windows)]
        {
            // Try NTFS directory junction first (works without Administrator privilege on Windows).
            let status = std::process::Command::new("cmd")
                .args([
                    "/C",
                    "mklink",
                    "/J",
                    &link_path.to_string_lossy(),
                    &outside_dir.path().to_string_lossy(),
                ])
                .output()
                .expect("failed to invoke mklink /J");
            assert!(
                status.status.success(),
                "mklink /J failed: {}",
                String::from_utf8_lossy(&status.stderr)
            );
        }

        let err = resolve_within_workspace(
            workspace_dir.path(),
            "escape_link/outside_secret.txt",
            &PathCheckOptions::default(),
        )
        .unwrap_err();
        assert_eq!(err.code(), "workspace_escape");

        // Even accessing the link root itself must fail closed.
        let err_root = resolve_within_workspace(
            workspace_dir.path(),
            "escape_link",
            &PathCheckOptions::default(),
        )
        .unwrap_err();
        assert_eq!(err_root.code(), "workspace_escape");
    }

    #[test]
    fn validates_workspace_root_against_mdm_prefixes_and_sensitive_dirs() {
        let base = TempDir::new().unwrap();
        let allowed_parent = base.path().join("projects");
        let repo = allowed_parent.join("lumen");
        let disallowed = base.path().join("other");
        let ssh_dir = base.path().join(".ssh");
        fs::create_dir_all(&repo).unwrap();
        fs::create_dir_all(&disallowed).unwrap();
        fs::create_dir_all(&ssh_dir).unwrap();

        assert!(validate_workspace_root_for_mount(
            &repo,
            std::slice::from_ref(&allowed_parent),
            None
        )
        .is_ok());
        assert_eq!(
            validate_workspace_root_for_mount(&disallowed, &[allowed_parent], None)
                .unwrap_err()
                .code(),
            "workspace_escape"
        );
        assert_eq!(
            validate_workspace_root_for_mount(&ssh_dir, &[], None)
                .unwrap_err()
                .code(),
            "sensitive_path_denied"
        );
    }
}
